# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Typed domain models shared by the service layer and every transport.

Request models forbid unknown fields and are frozen. Response models are also
frozen where they carry immutable facts; collection-valued fields use tuples so
that a frozen instance cannot be mutated through a list reference.
"""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_ensure_utc)]


class Kind(StrEnum):
    PREFERENCE = "preference"
    INSTRUCTION = "instruction"
    DECISION = "decision"
    OBSERVATION = "observation"
    HYPOTHESIS = "hypothesis"
    PROCEDURE = "procedure"
    FAILURE = "failure"
    TASK_SUMMARY = "task_summary"


class Lifecycle(StrEnum):
    CANDIDATE = "candidate"
    PUBLISHED = "published"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


class EvidenceClass(StrEnum):
    UNVERIFIED = "unverified"
    SOURCE_CHECKED = "source_checked"
    REPRODUCED = "reproduced"
    OPERATOR_CONFIRMED = "operator_confirmed"


class NamespaceRole(StrEnum):
    READER = "reader"
    CONTRIBUTOR = "contributor"
    REVIEWER = "reviewer"
    MENTOR = "mentor"
    OPERATOR = "operator"


class ReviewResult(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    INCONCLUSIVE = "inconclusive"
    DUPLICATE = "duplicate"
    OUT_OF_SCOPE = "out_of_scope"


class ErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    APPROVAL_PENDING = "APPROVAL_PENDING"
    FORBIDDEN = "FORBIDDEN"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    REVISION_CONFLICT = "REVISION_CONFLICT"
    RATE_LIMITED = "RATE_LIMITED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    STORAGE_FULL = "STORAGE_FULL"
    REVIEW_INELIGIBLE = "REVIEW_INELIGIBLE"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    #: The supplied change-feed watermark cannot be resumed safely. The client
    #: must discard cached claims, clear cursors, and fetch fresh context.
    CURSOR_RESTART = "CURSOR_RESTART"
    #: A read snapshot is no longer usable; re-read authoritative state.
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    INTERNAL = "INTERNAL"


class ScopeDimension(StrEnum):
    """The seven scope dimensions that carry three-state applicability."""

    REPOSITORY = "repository"
    PROJECT = "project"
    VERSION = "version"
    COMMIT = "commit"
    COMPILER = "compiler"
    BACKEND = "backend"
    HOST = "host"


SCOPE_DIMENSIONS: tuple[str, ...] = tuple(dimension.value for dimension in ScopeDimension)


class ScopeMode(StrEnum):
    """How ``revision_policy.applicability`` was declared.

    ``exact`` is the default and legacy-compatible mapping: a concrete scope
    value is exact and an absent dimension is unknown. ``broad`` (also accepted
    under the legacy alias ``explicit``) means the write declared at least one
    dimension in ``applies_all``.
    """

    EXACT = "exact"
    BROAD = "broad"
    EXPLICIT = "explicit"


class FeedbackCategory(StrEnum):
    ESSENTIAL = "essential"
    HELPFUL = "helpful"
    IRRELEVANT = "irrelevant"
    MISLEADING = "misleading"
    OUTDATED = "outdated"
    CONTRADICTED = "contradicted"


class ChangeAction(StrEnum):
    """Deterministic durable change-feed actions.

    ``created`` is appended for every new revision, ``updated`` for a linked
    corroboration, and lifecycle transitions carry their own action. ``removed``
    is an IDs-only removal for archived, superseded, hard-expired, or forgotten
    content.
    """

    CREATED = "created"
    UPDATED = "updated"
    PUBLISHED = "published"
    DISPUTED = "disputed"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"
    REMOVED = "removed"


class _StrictModel(BaseModel):
    """Base for request payloads: reject unknown keys, immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class _RequestModel(_StrictModel):
    """Marker base class for service request payloads."""


class _ResponseModel(BaseModel):
    """Base for service responses: reject unknown construction, frozen."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _normalize_scope_value(value: str) -> str:
    return value.strip().casefold()


class Scope(_RequestModel):
    """Scope of a claim. Unspecified dimensions are unknown, not wildcards.

    ``matches`` is symmetric and conservative: a known value on either side
    never matches an unknown value on the other side. ``satisfies`` is the
    directional variant used by retrieval, where the instance describes a stored
    entry and ``required`` describes what a caller asked for; a requirement that
    names a dimension cannot be met by an entry whose value is unknown, while an
    unconstrained caller field imposes no restriction.
    """

    repository: str | None = None
    project: str | None = None
    version: str | None = None
    commit: str | None = None
    compiler: str | None = None
    backend: str | None = None
    host: str | None = None

    def is_empty(self) -> bool:
        return not any(
            getattr(self, field)
            for field in ("repository", "project", "version", "commit", "compiler", "backend", "host")
        )

    def matches(self, other: Scope) -> bool:
        for field in ("repository", "project", "version", "commit", "compiler", "backend", "host"):
            left = getattr(self, field)
            right = getattr(other, field)
            if left is None and right is None:
                continue
            if left is None or right is None:
                return False
            if _normalize_scope_value(left) != _normalize_scope_value(right):
                return False
        return True

    def satisfies(self, required: Scope) -> bool:
        for field in ("repository", "project", "version", "commit", "compiler", "backend", "host"):
            wanted = getattr(required, field)
            if wanted is None:
                continue
            actual = getattr(self, field)
            if actual is None:
                return False
            if _normalize_scope_value(actual) != _normalize_scope_value(wanted):
                return False
        return True


class SourceRef(_RequestModel):
    """A source attached to a revision; provenance is never inferred."""

    source_id: str | None = None
    kind: str = Field(min_length=1)
    role: str = "supporting"
    identity: str | None = None
    uri: str | None = None
    snapshot_hash: str | None = None
    trust: str = "agent_reported"
    detail: str | None = None
    created_at: UtcDatetime | None = None


class EvidenceRef(_RequestModel):
    """Reference to a bounded evidence object stored by the gateway."""

    evidence_id: str = Field(min_length=1)
    sha256: str | None = None
    size_bytes: int | None = Field(default=None, ge=0)
    media_type: str | None = None
    name: str | None = None
    redacted: bool = False


class ProvenanceRef(_RequestModel):
    """A typed relation from the new revision to an existing revision."""

    to_revision_id: str = Field(min_length=1)
    relation: str = Field(min_length=1)


class EntryPayload(_RequestModel):
    """The content of one entry revision; identity and state are added later."""

    kind: Kind
    title: str = Field(min_length=1)
    claim: str = Field(min_length=1)
    conditions: str | None = None
    expected_result: str | None = None
    limitations: str | None = None
    tags: tuple[str, ...] = ()
    scope: Scope = Field(default_factory=Scope)
    observed_at: UtcDatetime = Field(default_factory=_utcnow)
    valid_from: UtcDatetime | None = None
    valid_until: UtcDatetime | None = None
    last_verified_at: UtcDatetime | None = None
    source_role: str = "agent_interpretation"
    evidence_class: EvidenceClass = EvidenceClass.UNVERIFIED
    sensitivity: str = "normal"
    lifecycle: Lifecycle | None = None
    applies_all: tuple[ScopeDimension, ...] = ()
    sources: tuple[SourceRef, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    contributors: tuple[str, ...] = ()
    provenance: tuple[ProvenanceRef, ...] = ()

    @field_validator("tags")
    @classmethod
    def _strip_tags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for tag in value:
            normalized = tag.strip()
            if normalized and normalized not in cleaned:
                cleaned.append(normalized)
        return tuple(cleaned)

    @field_validator("applies_all")
    @classmethod
    def _dedupe_applies_all(cls, value: tuple[ScopeDimension, ...]) -> tuple[ScopeDimension, ...]:
        cleaned: list[ScopeDimension] = []
        for dimension in value:
            if dimension not in cleaned:
                cleaned.append(dimension)
        return tuple(cleaned)

    @model_validator(mode="after")
    def _check_validity_window(self) -> Self:
        if (
            self.valid_from is not None
            and self.valid_until is not None
            and self.valid_from > self.valid_until
        ):
            raise ValueError("valid_from must not be after valid_until")
        for dimension in self.applies_all:
            if getattr(self.scope, dimension.value) is not None:
                raise ValueError(
                    f"scope dimension {dimension.value!r} cannot be both exact and in applies_all"
                )
        return self


class RecordRequest(_RequestModel):
    namespace: str = Field(min_length=1)
    entry: EntryPayload
    idempotency_key: str | None = Field(default=None, max_length=256)


class ProposeRevisionRequest(_RequestModel):
    entry_id: str = Field(min_length=1)
    expected_revision: str = Field(min_length=1)
    entry: EntryPayload
    idempotency_key: str | None = Field(default=None, max_length=256)


class RecordOutcomeRequest(_RequestModel):
    outcome: str = Field(min_length=1)
    task_label: str | None = None
    revision_ids: tuple[str, ...] = ()
    notes: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)


class SearchFilters(_RequestModel):
    namespace: str | None = None
    kinds: tuple[Kind, ...] = ()
    lifecycle: tuple[Lifecycle, ...] = ()
    evidence_class: EvidenceClass | None = None
    tags: tuple[str, ...] = ()
    scope: Scope = Field(default_factory=Scope)
    include_candidates: bool | None = None
    author_agent_id: str | None = None
    exact_phrase: bool = False


class SearchRequest(_RequestModel):
    query: str
    filters: SearchFilters = Field(default_factory=SearchFilters)
    max_results: int | None = Field(default=None, ge=1)
    max_bytes: int | None = Field(default=None, ge=1)
    cursor: str | None = None


#: Label for the byte-derived token number. It is an estimate, never a count
#: produced by a model tokenizer, so the method travels with every response.
TOKEN_ESTIMATE_METHOD = "utf8_bytes_div_4 (estimate, not a tokenizer count)"


class SearchResult(_ResponseModel):
    entry_id: str
    revision_id: str
    namespace: str
    kind: Kind
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    title: str
    claim: str
    tags: tuple[str, ...] = ()
    scope: Scope = Field(default_factory=Scope)
    score: float = 0.0
    updated_at: UtcDatetime | None = None
    low_trust: bool = False
    warnings: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()
    duplicate_of: str | None = None
    selection_reasons: tuple[str, ...] = ()


class SearchResponse(_ResponseModel):
    results: tuple[SearchResult, ...] = ()
    total: int = 0
    truncated: bool = False
    next_cursor: str | None = None
    approx_bytes: int = 0
    estimated_tokens: int = 0
    token_estimate_method: str = TOKEN_ESTIMATE_METHOD
    #: ``fts5`` when only the canonical lexical index answered, ``hybrid`` when
    #: an optional vector index contributed candidates.
    retrieval_backend: str = "fts5"
    semantic_used: bool = False
    reranked: bool = False
    index_generation: str | None = None
    warnings: tuple[str, ...] = ()


class ReviewView(_ResponseModel):
    review_id: str
    reviewer_agent_id: str
    result: ReviewResult
    method: str
    created_at: UtcDatetime | None = None


class RevisionSummary(_ResponseModel):
    revision_id: str
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    title: str
    author_agent_id: str
    created_at: UtcDatetime
    is_current: bool = False


class EntryDetail(_ResponseModel):
    entry_id: str
    namespace: str
    current_revision_id: str | None = None
    revision_id: str
    prev_revision_id: str | None = None
    kind: Kind
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    title: str
    claim: str
    conditions: str | None = None
    expected_result: str | None = None
    limitations: str | None = None
    tags: tuple[str, ...] = ()
    scope: Scope = Field(default_factory=Scope)
    observed_at: UtcDatetime
    valid_from: UtcDatetime | None = None
    valid_until: UtcDatetime | None = None
    last_verified_at: UtcDatetime | None = None
    sensitivity: str = "normal"
    author_agent_id: str
    author_root_id: str
    contributors: tuple[str, ...] = ()
    source_role: str = "agent_interpretation"
    content_hash: str
    created_at: UtcDatetime
    sources: tuple[SourceRef, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    reviews: tuple[ReviewView, ...] = ()
    history: tuple[RevisionSummary, ...] = ()
    warnings: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()
    duplicate_of: str | None = None
    next_cursor: str | None = None
    approx_bytes: int = 0


class Grant(_ResponseModel):
    namespace: str
    role: NamespaceRole
    grant_id: str | None = None
    agent_id: str | None = None
    created_at: UtcDatetime | None = None
    expires_at: UtcDatetime | None = None
    revoked_at: UtcDatetime | None = None


class Registration(_ResponseModel):
    agent_id: str
    root_agent_id: str
    session_id: str
    actor_handle: str
    session_token: str = Field(repr=False)
    expires_at: UtcDatetime
    grants: tuple[Grant, ...] = ()


class Delegation(_ResponseModel):
    ticket: str
    parent_agent_id: str
    root_agent_id: str
    expires_at: UtcDatetime


class MentorRequest(_ResponseModel):
    request_id: str
    code: str
    state: str
    namespace: str
    scopes: tuple[str, ...] = ()
    expires_at: UtcDatetime
    approved_at: UtcDatetime | None = None


class ReviewJob(_ResponseModel):
    job_id: str
    entry_id: str
    revision_id: str
    state: str
    priority: float = 0.0
    created_at: UtcDatetime
    attempts: int = 0
    lease_owner: str | None = None
    lease_id: str | None = None
    lease_expires_at: UtcDatetime | None = None
    namespace: str | None = None
    kind: Kind | None = None
    title: str | None = None
    claim: str | None = None
    scope: Scope = Field(default_factory=Scope)


class ReviewFilters(_RequestModel):
    namespace: str | None = None
    kinds: tuple[Kind, ...] = ()
    tags: tuple[str, ...] = ()
    scope: Scope = Field(default_factory=Scope)


class SubmitReviewRequest(_RequestModel):
    entry_id: str = Field(min_length=1)
    revision_id: str = Field(min_length=1)
    result: ReviewResult
    method: str = Field(min_length=1)
    job_id: str | None = None
    lease_id: str | None = None
    evidence: str | None = None
    conditions: str | None = None
    limitations: str | None = None
    evidence_class: EvidenceClass | None = None
    idempotency_key: str | None = Field(default=None, max_length=256)


class SubmitReviewResult(_ResponseModel):
    review_id: str
    entry_id: str
    revision_id: str
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    published: bool = False
    job_state: str = "done"
    entry_current_revision_id: str | None = None


class WriteResult(_ResponseModel):
    entry: EntryDetail
    duplicate: bool = False
    idempotent: bool = False
    created: bool = True
    #: Revision a ``propose_revision`` call created. It is pending review, so it
    #: is not served: ``entry.current_revision_id`` still names the previous one.
    pending_revision_id: str | None = None


class ContextBundle(_ResponseModel):
    results: tuple[SearchResult, ...] = ()
    namespaces: tuple[str, ...] = ()
    approx_bytes: int = 0
    truncated: bool = False
    estimated_tokens: int = 0
    token_estimate_method: str = TOKEN_ESTIMATE_METHOD
    retrieval_backend: str = "fts5"
    semantic_used: bool = False
    reranked: bool = False
    index_generation: str | None = None
    warnings: tuple[str, ...] = ()


class TaskOutcome(_ResponseModel):
    outcome_id: str
    agent_id: str
    session_id: str
    task_label: str | None = None
    outcome: str
    revision_ids: tuple[str, ...] = ()
    notes: str | None = None
    created_at: UtcDatetime


class ProtocolInfo(_ResponseModel):
    name: str = "knowlageMCP"
    version: str
    protocol_version: str
    schema_version: int
    tool_names: tuple[str, ...] = ()
    resource_uri: str | None = None
    features: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    limits: dict[str, int] = Field(default_factory=dict)
    skill_digest: str | None = None
    mentor_uri: str | None = None
    mentor_digest: str | None = None
    startup_instructions: str | None = None


class SessionInfo(_ResponseModel):
    session_id: str
    agent_id: str
    root_agent_id: str
    actor_handle: str
    created_at: UtcDatetime
    last_seen_at: UtcDatetime
    idle_expires_at: UtcDatetime
    absolute_expires_at: UtcDatetime
    revoked_at: UtcDatetime | None = None
    grants: tuple[Grant, ...] = ()


class Namespace(_ResponseModel):
    name: str = Field(min_length=1)
    kind: str = "shared"
    description: str | None = None
    created_at: UtcDatetime | None = None


class AdminEntryView(_ResponseModel):
    entry_id: str
    namespace: str
    current_revision_id: str | None = None
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    title: str
    claim: str
    scope: Scope = Field(default_factory=Scope)
    author_agent_id: str
    created_at: UtcDatetime
    updated_at: UtcDatetime | None = None
    sources: tuple[SourceRef, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    reviews: tuple[ReviewView, ...] = ()


class CheckpointItem(_RequestModel):
    """One item in an atomic checkpoint batch (wraps an ``EntryPayload``)."""

    entry: EntryPayload
    importance: int = Field(default=3, ge=1, le=5)
    scope_mode: ScopeMode | None = None
    review_after: UtcDatetime | None = None
    applies_all: tuple[ScopeDimension, ...] = ()
    topics: tuple[str, ...] = ()
    entry_id: str | None = Field(default=None, min_length=1)
    expected_revision: str | None = Field(default=None, min_length=1)
    links: tuple[ProvenanceRef, ...] = ()

    @field_validator("applies_all")
    @classmethod
    def _dedupe_applies_all(cls, value: tuple[ScopeDimension, ...]) -> tuple[ScopeDimension, ...]:
        cleaned: list[ScopeDimension] = []
        for dimension in value:
            if dimension not in cleaned:
                cleaned.append(dimension)
        return tuple(cleaned)

    @field_validator("topics")
    @classmethod
    def _normalize_topics(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for topic in value:
            normalized = topic.strip()
            if not normalized:
                raise ValueError("topic slugs must not be empty")
            if len(normalized.encode("utf-8")) > 128:
                raise ValueError("topic slug exceeds 128 bytes")
            if normalized not in cleaned:
                cleaned.append(normalized)
        if len(cleaned) > 16:
            raise ValueError("at most 16 topics are allowed per item")
        return tuple(cleaned)

    @model_validator(mode="after")
    def _check_item(self) -> Self:
        if (self.entry_id is None) != (self.expected_revision is None):
            raise ValueError("entry_id and expected_revision must be supplied together")
        combined = set(self.entry.applies_all) | set(self.applies_all)
        for dimension in combined:
            if getattr(self.entry.scope, dimension.value) is not None:
                raise ValueError(
                    f"scope dimension {dimension.value!r} cannot be both exact and in applies_all"
                )
        if self.scope_mode == ScopeMode.EXACT and combined:
            raise ValueError("scope_mode 'exact' contradicts applies_all")
        if self.scope_mode in {ScopeMode.BROAD, ScopeMode.EXPLICIT} and not combined:
            raise ValueError("scope_mode 'broad' requires at least one applies_all dimension")
        return self


class CaptureCheckpointRequest(_RequestModel):
    namespace: str = Field(min_length=1)
    event: str = Field(min_length=1, max_length=128)
    items: tuple[CheckpointItem, ...] = Field(min_length=1, max_length=3)
    idempotency_key: str = Field(min_length=1, max_length=256)

    @field_validator("namespace", "event", "idempotency_key")
    @classmethod
    def _strip_nonempty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field must not be blank")
        return cleaned


class CheckpointResultItem(_ResponseModel):
    action: str
    entry_id: str
    revision_id: str
    lifecycle: Lifecycle
    evidence_class: EvidenceClass


class CaptureCheckpointResult(_ResponseModel):
    items: tuple[CheckpointResultItem, ...] = ()
    idempotent: bool = False


class ChangeEvent(_ResponseModel):
    action: str
    entry_id: str | None = None
    revision_id: str | None = None
    lifecycle: Lifecycle | None = None
    evidence_class: EvidenceClass | None = None
    claim: str | None = None
    scope: Scope = Field(default_factory=Scope)
    conditions: str | None = None
    warnings: tuple[str, ...] = ()


class ChangesSinceRequest(_RequestModel):
    watermark: str = Field(min_length=1, max_length=512)
    max_bytes: int | None = Field(default=None, ge=1)


class ChangesSinceResponse(_ResponseModel):
    events: tuple[ChangeEvent, ...] = ()
    watermark: str
    more: bool = False


class SaveTaskNoteRequest(_RequestModel):
    """A private task note bound to the authenticated task family.

    Root and task identities are server-derived; the strict request model
    rejects any caller-supplied ``root_id`` or ``task_id`` field.
    """

    namespace: str = Field(min_length=1)
    text: str = Field(min_length=1)
    expires_in_seconds: int | None = Field(default=None, ge=1, le=14 * 86400)

    @field_validator("namespace")
    @classmethod
    def _strip_namespace(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("namespace must not be blank")
        return cleaned


class TaskNoteView(_ResponseModel):
    note_id: str
    namespace: str
    text: str
    created_at: UtcDatetime
    expires_at: UtcDatetime


class TaskNotesResponse(_ResponseModel):
    notes: tuple[TaskNoteView, ...] = ()


class RecordFeedbackRequest(_RequestModel):
    revision_id: str = Field(min_length=1)
    feedback: FeedbackCategory
    reason: str | None = Field(default=None, max_length=64)
    estimated_time_saved_minutes: int | None = Field(default=None, ge=0, le=1_000_000)
    idempotency_key: str | None = Field(default=None, max_length=256)

    @field_validator("reason")
    @classmethod
    def _validate_reason_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > 64:
            raise ValueError("reason code exceeds 64 characters")
        if not all(char.isalnum() or char in "_.:-" for char in cleaned):
            raise ValueError("reason code must be a bounded alphanumeric code")
        return cleaned


class FeedbackView(_ResponseModel):
    feedback_id: str
    revision_id: str
    feedback: FeedbackCategory
    reason: str | None = None
    estimated_time_saved_minutes: int | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime | None = None
    idempotent: bool = False


class ServiceError(Exception):
    """Transport-independent service failure.

    Every service method raises this; transports map it to an envelope. The
    message is safe to show to a client and must never contain a token or a
    host path.
    """

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        retry_after_s: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        if isinstance(code, ErrorCode):
            normalized = code
        else:
            try:
                normalized = ErrorCode(code)
            except ValueError:
                normalized = ErrorCode.INTERNAL
        super().__init__(message)
        self.code: ErrorCode = normalized
        self.message = message
        self.retry_after_s = retry_after_s
        self.details = details

    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"

    def to_envelope(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code.value, "message": self.message}
        if self.retry_after_s is not None:
            error["retry_after_s"] = self.retry_after_s
        if self.details:
            error["details"] = self.details
        return {"ok": False, "error": error}


#: Canonical names that live with their owning phase module. Importing them
#: from ``knowlage_mcp.models`` resolves lazily to the same classes so existing
#: module-local imports and ``from knowlage_mcp.models import ...`` stay
#: identical without creating import cycles at package load time.
_LAZY_MODEL_EXPORTS: dict[str, tuple[str, str]] = {
    "Applicability": (".policy", "Applicability"),
    "ApplicabilityMatch": (".policy", "ApplicabilityMatch"),
    "ScopeMatch": (".policy", "ScopeMatch"),
    "RetrievalMode": (".retrieval", "RetrievalMode"),
    "CompactResult": (".retrieval", "CompactResult"),
    "CompactContextBundle": (".retrieval", "CompactContextBundle"),
    "SearchCompactRequest": (".retrieval", "SearchCompactRequest"),
    "CompactSearchResponse": (".retrieval", "CompactSearchResponse"),
    "RelatedHint": (".retrieval", "RelatedHint"),
    "FindRelatedRequest": (".retrieval", "FindRelatedRequest"),
    "FindRelatedResponse": (".retrieval", "FindRelatedResponse"),
    "SummaryStatus": (".topics", "SummaryStatus"),
    "ConsolidationOperation": (".topics", "ConsolidationOperation"),
    "GetTopicRequest": (".topics", "GetTopicRequest"),
    "SummaryLineView": (".topics", "SummaryLineView"),
    "TopicView": (".topics", "TopicView"),
    "ReviewConsolidateRequest": (".topics", "ReviewConsolidateRequest"),
    "ConsolidationResult": (".topics", "ConsolidationResult"),
    "FeedbackResult": (".feedback", "FeedbackResult"),
    "UtilityBreakdown": (".feedback", "UtilityBreakdown"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_MODEL_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(importlib.import_module(module_name, __package__), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY_MODEL_EXPORTS})


__all__ = [
    "SCOPE_DIMENSIONS",
    "TOKEN_ESTIMATE_METHOD",
    "AdminEntryView",
    "CaptureCheckpointRequest",
    "CaptureCheckpointResult",
    "ChangeAction",
    "ChangeEvent",
    "ChangesSinceRequest",
    "ChangesSinceResponse",
    "CheckpointItem",
    "CheckpointResultItem",
    "ContextBundle",
    "Delegation",
    "EntryDetail",
    "EntryPayload",
    "ErrorCode",
    "EvidenceClass",
    "EvidenceRef",
    "FeedbackCategory",
    "FeedbackView",
    "Grant",
    "Kind",
    "Lifecycle",
    "MentorRequest",
    "Namespace",
    "NamespaceRole",
    "ProposeRevisionRequest",
    "ProtocolInfo",
    "ProvenanceRef",
    "RecordFeedbackRequest",
    "RecordOutcomeRequest",
    "RecordRequest",
    "Registration",
    "ReviewFilters",
    "ReviewJob",
    "ReviewResult",
    "ReviewView",
    "RevisionSummary",
    "SaveTaskNoteRequest",
    "Scope",
    "ScopeDimension",
    "ScopeMode",
    "SearchFilters",
    "SearchRequest",
    "SearchResponse",
    "SearchResult",
    "ServiceError",
    "SessionInfo",
    "SourceRef",
    "SubmitReviewRequest",
    "SubmitReviewResult",
    "TaskNoteView",
    "TaskNotesResponse",
    "TaskOutcome",
    "UtcDatetime",
    "WriteResult",
]
__all__.extend(sorted(_LAZY_MODEL_EXPORTS))
