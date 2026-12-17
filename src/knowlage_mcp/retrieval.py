# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""ACL-first FTS5 retrieval, bounded context, cursor paging, and entry detail."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from typing import Any, TypeVar, overload

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from .budget import envelope_bytes, settle_response
from .config import Config
from .db import Database, database_epoch, iso, parse_iso
from .integrations.base import RerankCandidate, VectorHit, VectorItem
from .integrations.registry import IntegrationRegistry
from .knowledge import _grant_generation, build_entry_detail
from .models import (
    SCOPE_DIMENSIONS,
    TOKEN_ESTIMATE_METHOD,
    ContextBundle,
    EntryDetail,
    ErrorCode,
    EvidenceClass,
    Kind,
    Lifecycle,
    Scope,
    SearchFilters,
    SearchRequest,
    SearchResponse,
    SearchResult,
    ServiceError,
    SessionInfo,
)
from .policy import (
    PERSONAL_KIND,
    Applicability,
    ApplicabilityMatch,
    ScopeMatch,
    applicability_from_stored,
    match_applicability,
    namespace_kind,
    namespace_kinds,
    normalize_dimension,
    now_from,
    readable_namespaces,
    require_read,
)

_UTC = UTC
_CURSOR_PLACEHOLDER = "cs_" + "x" * 32
_WATERMARK_PLACEHOLDER = "wm_" + "x" * 32

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_QUOTED_RE = re.compile(r'"([^"]+)"')
_MAX_LIKE_TERMS = 16
#: Bound the candidate pool fed to ranking. Ranking is cheap over a few dozen
#: rows; the expensive part is materializing every FTS/LIKE match first.
_MAX_CANDIDATE_POOL = 100
#: Reciprocal-rank-fusion constant. The standardized value damps the top ranks
#: so a lexical and a vector hit agree on ordering without either dominating.
_RRF_K = 60
#: Keep provenance lookups under SQLite's default parameter limit.
_CONTRADICTION_CHUNK = 400

_LIFECYCLE_RANK = {
    Lifecycle.PUBLISHED: 0,
    Lifecycle.DISPUTED: 1,
    Lifecycle.CANDIDATE: 2,
    Lifecycle.SUPERSEDED: 3,
    Lifecycle.ARCHIVED: 4,
}
_EVIDENCE_STRENGTH = {
    EvidenceClass.UNVERIFIED: 1,
    EvidenceClass.SOURCE_CHECKED: 2,
    EvidenceClass.REPRODUCED: 3,
    EvidenceClass.OPERATOR_CONFIRMED: 4,
}

#: A result may state at most this many selection reasons. The set is a short
#: explanation, not a ranking trace.
_MAX_SELECTION_REASONS = 5

_ResponseT = TypeVar("_ResponseT", SearchResponse, ContextBundle)


class RetrievalMode(StrEnum):
    """Trust mode for compact context startup."""

    IMMEDIATE = "immediate"
    VERIFIED = "verified"


class _CompactBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CompactResult(_CompactBase):
    """Compact result row; empty optional fields are omitted on serialization."""

    entry_id: str
    revision_id: str
    kind: Kind
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    claim: str
    scope: Scope = Field(default_factory=Scope)
    title: str | None = None
    conditions: str | None = None
    limitations: str | None = None
    warnings: tuple[str, ...] = ()
    duplicate_of: str | None = None
    disputed: bool = False
    pending_correction: bool = False

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        always = {"entry_id", "revision_id", "kind", "lifecycle", "evidence_class", "claim"}
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key in always:
                out[key] = value
                continue
            if key == "scope":
                if isinstance(value, Mapping):
                    cleaned = {
                        str(k): v
                        for k, v in value.items()
                        if v is not None and v != "" and v != [] and v != {}
                    }
                    if cleaned:
                        out[key] = cleaned
                continue
            if isinstance(value, bool):
                if value:
                    out[key] = value
                continue
            if value is None or value == "" or value == [] or value == () or value == {}:
                continue
            out[key] = value
        return out


class CompactContextBundle(_CompactBase):
    results: tuple[CompactResult, ...] = ()
    namespaces: tuple[str, ...] = ()
    watermark: str = ""
    truncation: dict[str, Any] | bool = False
    warnings: tuple[str, ...] = ()
    approx_bytes: int = 0
    estimated_tokens: int = 0
    token_estimate_method: str = TOKEN_ESTIMATE_METHOD
    retrieval_backend: str = "fts5"
    semantic_used: bool = False
    reranked: bool = False
    index_generation: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        always = {
            "results",
            "namespaces",
            "watermark",
            "approx_bytes",
            "estimated_tokens",
            "token_estimate_method",
            "retrieval_backend",
        }
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key in always:
                out[key] = value
                continue
            if isinstance(value, bool):
                if value:
                    out[key] = value
                continue
            if value is None or value == "" or value == [] or value == () or value == {}:
                continue
            out[key] = value
        return out


class SearchCompactRequest(_CompactBase):
    query: str
    filters: SearchFilters = Field(default_factory=SearchFilters)
    mode: ScopeMatch = ScopeMatch.APPLICABLE
    max_results: int | None = Field(default=None, ge=1)
    max_bytes: int | None = Field(default=None, ge=1)
    cursor: str | None = None


class CompactSearchResponse(_CompactBase):
    results: tuple[CompactResult, ...] = ()
    next_cursor: str | None = None
    incomplete: bool = False
    incomplete_reason: str | None = None
    approx_bytes: int = 0
    estimated_tokens: int = 0
    token_estimate_method: str = TOKEN_ESTIMATE_METHOD
    retrieval_backend: str = "fts5"
    semantic_used: bool = False
    reranked: bool = False
    index_generation: str | None = None
    warnings: tuple[str, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        always = {
            "results",
            "approx_bytes",
            "estimated_tokens",
            "token_estimate_method",
            "retrieval_backend",
        }
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key in always:
                out[key] = value
                continue
            if isinstance(value, bool):
                if value:
                    out[key] = value
                continue
            if value is None or value == "" or value == [] or value == () or value == {}:
                continue
            out[key] = value
        return out


class RelatedHint(_CompactBase):
    kind: str
    entry_id: str
    revision_id: str
    title: str
    claim: str | None = None
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    warnings: tuple[str, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        always = {"kind", "entry_id", "revision_id", "title", "lifecycle", "evidence_class"}
        return {
            key: value
            for key, value in data.items()
            if key in always
            or (value is not None and value != "" and value != [] and value != () and value != {})
        }


class FindRelatedRequest(_CompactBase):
    namespace: str = Field(min_length=1)
    claim: str = Field(min_length=1)
    scope: Scope = Field(default_factory=Scope)
    topics: tuple[str, ...] = ()
    max_results: int = Field(default=5, ge=1, le=5)


class FindRelatedResponse(_CompactBase):
    hints: tuple[RelatedHint, ...] = ()


def _bounded_reasons(reasons: Iterable[str], *, limit: int = _MAX_SELECTION_REASONS) -> tuple[str, ...]:
    return tuple(dict.fromkeys(reasons))[:limit]


def _identifier_tokens(value: str) -> set[str]:
    """Casefold identifier-shaped tokens: punctuation, digits, or CamelCase.

    Trailing sentence punctuation is trimmed so a prose colon or full stop does
    not turn an ordinary word into an identifier anchor.
    """
    found: set[str] = set()
    for match in re.finditer(r"[A-Za-z_][A-Za-z0-9_.:/\\-]*", value):
        token = match.group(0).rstrip(".:/\\-")
        if not token:
            continue
        has_marker = any(char in token for char in "_.:/\\-")
        mixed = any(char.isalpha() for char in token) and any(char.isdigit() for char in token)
        camel = any(left.islower() and right.isupper() for left, right in pairwise(token)) or (
            len(token) > 1
            and token.isalpha()
            and any(char.isupper() for char in token[1:])
            and token[0].islower()
        )
        if has_marker or mixed or camel:
            found.add(token.casefold())
    return found


def _identifier_text(title: str | None, claim: str | None, conditions: str | None) -> str:
    """Text searched for exact identifiers: title, claim, and conditions only.

    Tags are deliberately excluded so a common tag such as a component name
    cannot mark hundreds of unrelated entries as exact identifier matches.
    """
    return " ".join(part for part in (title or "", claim or "", conditions or "") if part)


def _quoted_phrase_expression(phrase: str) -> str:
    return '"' + phrase.replace('"', '""') + '"'


def _fts_distinctive_match(
    distinctive: Iterable[str],
    *,
    exact_phrase: bool,
    stripped_query: str,
    phrase: str | None,
) -> str:
    tokens = sorted(distinctive)
    token_expr = " OR ".join(_quoted_phrase_expression(token) for token in tokens)
    if len(tokens) == 1:
        token_expr = _quoted_phrase_expression(tokens[0])
    phrase_expr: str | None = None
    if exact_phrase and stripped_query:
        phrase_expr = _quoted_phrase_expression(stripped_query)
    elif phrase:
        phrase_expr = _quoted_phrase_expression(phrase)
    if phrase_expr is not None:
        return f"{phrase_expr} AND ({token_expr})"
    return token_expr


def _exact_identifier_match(
    query: str,
    candidate: dict[str, Any],
    identifiers: set[str] | None = None,
) -> bool:
    wanted = identifiers if identifiers is not None else _identifier_tokens(query)
    if not wanted:
        return False
    haystack = _identifier_text(candidate.get("title"), candidate.get("claim"), candidate.get("conditions"))
    return bool(wanted & _identifier_tokens(haystack))


def _with_token_estimate(model: _ResponseT) -> _ResponseT:
    """Attach a byte-derived token estimate fixed to the serialized payload.

    Iterating once or twice makes the number consistent with the payload that
    actually includes ``estimated_tokens``; it is an estimate, not a tokenizer
    count, and the response says so in ``token_estimate_method``.
    """
    estimate = 0
    candidate = model
    for _ in range(4):
        candidate = model.model_copy(update={"estimated_tokens": estimate})
        payload = json.dumps(
            candidate.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        next_estimate = (len(payload) + 3) // 4
        if next_estimate == estimate:
            return candidate
        estimate = next_estimate
    return candidate.model_copy(update={"estimated_tokens": estimate})


_STOP_WORDS = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "of",
        "on",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
    }
)


def _meaningful_tokens(query: str) -> list[str]:
    tokens = [token.casefold() for token in tokenize(query)]
    return [token for token in tokens if token not in _STOP_WORDS and len(token) >= 2]


def _parse_optional_instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = str(value)
    if not text:
        return None
    try:
        return parse_iso(text)
    except ValueError:
        return None


def _in_valid_window(valid_from: Any, valid_until: Any, at: datetime) -> bool:
    """Half-open ``[valid_from, valid_until)`` with unbounded null endpoints."""
    start = _parse_optional_instant(valid_from)
    end = _parse_optional_instant(valid_until)
    if start is not None and at < start.astimezone(UTC):
        return False
    return not (end is not None and at >= end.astimezone(UTC))


def _json_tags(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return ()
    if isinstance(parsed, list):
        return tuple(str(item) for item in parsed)
    return ()


def _json_scope(raw: Any) -> Scope:
    if isinstance(raw, Scope):
        return raw
    if not raw:
        return Scope()
    if isinstance(raw, Mapping):
        return Scope.model_validate(dict(raw))
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return Scope()
    if isinstance(parsed, dict):
        return Scope.model_validate(parsed)
    return Scope()


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _extract_phrase(query: str, exact_phrase: bool) -> str | None:
    stripped = query.strip()
    if not stripped:
        return None
    if exact_phrase:
        return stripped
    quoted = _QUOTED_RE.search(stripped)
    if quoted is not None:
        return quoted.group(1)
    return None


def _identifier_haystack(candidate: _CompactCandidate) -> str:
    return _identifier_text(candidate.title, candidate.claim, candidate.conditions)


def _exact_identifier(candidate: _CompactCandidate, identifiers: set[str]) -> bool:
    if not identifiers:
        return False
    return bool(identifiers & _identifier_tokens(_identifier_haystack(candidate)))


def _shorten_claim(
    claim: str,
    *,
    limit: int = 240,
    protected: bool = False,
) -> str | None:
    """Return a complete short statement, or ``None`` when unsafe to shorten.

    Protected tokens (negations, numbers with units) that would be cut away
    prevent shortening so negation, units, scope or dispute markers are never
    silently lost.
    """
    encoded = claim.encode("utf-8")
    if len(encoded) <= limit:
        return claim
    if protected:
        return None
    text = encoded[:limit].decode("utf-8", errors="ignore")
    # Find safe word boundary.
    cut = text.rfind(" ")
    if cut <= 0:
        cut = len(text)
    candidate_text = text[:cut].rstrip()
    if not candidate_text:
        return None
    protected_pattern = re.compile(
        r"\b(?:not|no|never|without|cannot|can't|except|unless|none|neither)\b|"
        r"\d+(?:\.\d+)?\s*[A-Za-zµμ%°]+",
        re.IGNORECASE,
    )
    for match in protected_pattern.finditer(claim):
        if match.start() >= cut:
            return None
    shortened = candidate_text + "…"
    if len(shortened.encode("utf-8")) > limit + 4:
        return None
    return shortened


@dataclass
class _CompactCandidate:
    entry_id: str
    revision_id: str
    namespace: str
    slot: str
    kind: Kind
    lifecycle: Lifecycle
    evidence_class: EvidenceClass
    title: str
    claim: str
    conditions: str | None
    expected_result: str | None
    limitations: str | None
    tags: tuple[str, ...]
    scope: Scope
    author_agent_id: str
    author_root_id: str
    contributors: str
    source_role: str
    observed_at: datetime | None
    valid_from: datetime | None
    valid_until: datetime | None
    last_verified_at: datetime | None
    created_at: datetime | None
    content_hash: str
    applicability: Applicability
    importance: int
    scope_mode: str
    review_after: datetime | None
    semantic_hash: str
    evidence_count: int
    bm25: float | None = None
    channels: set[str] = field(default_factory=set)
    match: ApplicabilityMatch | None = None
    score: float = 0.0
    exact_identifier: bool = False
    exact_phrase: bool = False
    distinctive_matches: int = 0
    match_coverage: float = 0.0
    warnings: list[str] = field(default_factory=list)
    disputed: bool = False
    pending_correction: bool = False
    duplicate_of: str | None = None
    latest_verified: datetime | None = None


@dataclass
class _PageSnapshot:
    handle: str
    agent_id: str
    session_id: str
    query_hash: str
    revision_ids: tuple[str, ...]
    created_at: float
    expires_at: float
    db_epoch: str
    grant_generation: str
    filters: SearchFilters
    scope_scope: Scope
    scope_match: ScopeMatch
    lifecycles: frozenset[Lifecycle]
    namespaces: tuple[str, ...]
    query: str
    topic_ids: tuple[str, ...] = ()


def _row_compact_candidate(row: sqlite3.Row, *, bm25: float | None = None) -> _CompactCandidate:
    return _CompactCandidate(
        entry_id=str(row["entry_id"]),
        revision_id=str(row["revision_id"]),
        namespace=str(row["namespace"]),
        slot=str(row["slot"]),
        kind=Kind(str(row["kind"])),
        lifecycle=Lifecycle(str(row["lifecycle"])),
        evidence_class=EvidenceClass(str(row["evidence_class"])),
        title=str(row["title"]),
        claim=str(row["claim"]),
        conditions=row["conditions"],
        expected_result=row["expected_result"],
        limitations=row["limitations"],
        tags=_json_tags(row["tags"]),
        scope=_json_scope(row["scope"]),
        author_agent_id=str(row["author_agent_id"]),
        author_root_id=str(row["author_root_id"]),
        contributors=str(row["contributors"] or "[]"),
        source_role=str(row["source_role"]),
        observed_at=_parse_optional_instant(row["observed_at"]),
        valid_from=_parse_optional_instant(row["valid_from"]),
        valid_until=_parse_optional_instant(row["valid_until"]),
        last_verified_at=_parse_optional_instant(row["last_verified_at"]),
        created_at=_parse_optional_instant(row["created_at"]),
        content_hash=str(row["content_hash"]),
        applicability=applicability_from_stored(row["applicability"]),
        importance=int(row["importance"]),
        scope_mode=str(row["scope_mode"]),
        review_after=_parse_optional_instant(row["review_after"]),
        semantic_hash=str(row["semantic_hash"]),
        evidence_count=int(row["evidence_count"] or 0),
        bm25=bm25,
    )


def hydrate_compact_results(
    conn: sqlite3.Connection,
    session: SessionInfo,
    revision_ids: Sequence[str],
    at: datetime,
) -> dict[str, CompactResult]:
    """Hydrate readable, non-expired revisions into compact result rows.

    Unreadable, forgotten, superseded, archived, and hard-expired revisions are
    omitted without exposing their IDs or reasons. Callers may pass any order;
    the returned mapping preserves the requested order in insertion order.
    """
    unique = [str(revision_id) for revision_id in dict.fromkeys(revision_ids)]
    if not unique:
        return {}
    readable = readable_namespaces(conn, str(session.agent_id), at)
    placeholders = ",".join("?" for _ in unique)
    rows = conn.execute(
        f"""
        SELECT r.revision_id, r.entry_id, d.namespace, d.slot, r.kind, r.title, r.claim,
               r.conditions, r.expected_result, r.limitations, r.tags, r.scope,
               r.author_agent_id, r.author_root_id, r.contributors, r.source_role,
               r.observed_at, r.valid_from, r.valid_until, r.last_verified_at, r.created_at,
               r.lifecycle, r.evidence_class, r.content_hash,
               COALESCE(rp.applicability, '{{}}') AS applicability,
               COALESCE(rp.importance, 3) AS importance,
               COALESCE(rp.scope_mode, 'exact') AS scope_mode,
               rp.review_after,
               COALESCE(rp.semantic_hash, r.content_hash) AS semantic_hash,
               (SELECT COUNT(*) FROM evidence_objects ev WHERE ev.revision_id = r.revision_id)
                   AS evidence_count
        FROM discovery d
        JOIN entry_revisions r ON r.revision_id = d.revision_id
        JOIN entries e ON e.entry_id = d.entry_id
        LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
        WHERE r.revision_id IN ({placeholders})
        """,
        tuple(unique),
    ).fetchall()
    by_revision = {str(row["revision_id"]): row for row in rows}
    hydrated: dict[str, CompactResult] = {}
    for revision_id in unique:
        row = by_revision.get(revision_id)
        if row is None:
            continue
        if str(row["namespace"]) not in readable:
            continue
        lifecycle = Lifecycle(str(row["lifecycle"]))
        if lifecycle in (Lifecycle.ARCHIVED, Lifecycle.SUPERSEDED):
            continue
        if not _in_valid_window(row["valid_from"], row["valid_until"], at):
            continue
        candidate = _row_compact_candidate(row)
        warnings: list[str] = []
        if lifecycle is Lifecycle.CANDIDATE:
            warnings.append("candidate: not yet reviewed")
        if lifecycle is Lifecycle.DISPUTED:
            warnings.append("disputed: conflicting evidence exists")
        if candidate.evidence_class is EvidenceClass.UNVERIFIED:
            warnings.append("unverified")
        review_after = candidate.review_after
        if review_after is not None and review_after <= at:
            warnings.append("review_after date passed; revalidate")
        contradictions = _contradictions_for_conn(conn, candidate.revision_id)
        readable_contradictions = []
        for other in contradictions:
            other_row = conn.execute(
                "SELECT e.namespace FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id "
                "WHERE r.revision_id = ?",
                (other,),
            ).fetchone()
            if other_row is not None and str(other_row["namespace"]) in readable:
                readable_contradictions.append(other)
        if readable_contradictions:
            candidate.disputed = True
            warnings.extend(f"conflict: contradicts revision {other}" for other in readable_contradictions)
        hydrated[candidate.revision_id] = CompactResult(
            entry_id=candidate.entry_id,
            revision_id=candidate.revision_id,
            kind=candidate.kind,
            lifecycle=candidate.lifecycle,
            evidence_class=candidate.evidence_class,
            claim=candidate.claim,
            scope=candidate.scope,
            title=candidate.title,
            conditions=candidate.conditions,
            limitations=candidate.limitations,
            warnings=tuple(dict.fromkeys(warnings)),
            disputed=candidate.disputed,
            pending_correction=candidate.pending_correction,
        )
    return hydrated


def _contradictions_for_conn(conn: sqlite3.Connection, revision_id: str) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT from_revision_id, to_revision_id FROM provenance_edges "
        "WHERE relation = 'contradicts' AND (from_revision_id = ? OR to_revision_id = ?)",
        (revision_id, revision_id),
    ).fetchall()
    found: list[str] = []
    for row in rows:
        other = (
            str(row["to_revision_id"])
            if str(row["from_revision_id"]) == revision_id
            else str(row["from_revision_id"])
        )
        if other != revision_id and other not in found:
            found.append(other)
    return tuple(found)


def _revision_namespaces(conn: sqlite3.Connection, revision_ids: Iterable[str]) -> dict[str, str]:
    """Resolve revision IDs to their entry namespace for ACL filtering."""
    unique = list(dict.fromkeys(str(revision_id) for revision_id in revision_ids))
    found: dict[str, str] = {}
    for start in range(0, len(unique), _CONTRADICTION_CHUNK):
        chunk = unique[start : start + _CONTRADICTION_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT r.revision_id, e.namespace
            FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id
            WHERE r.revision_id IN ({placeholders})
            """,
            tuple(chunk),
        ).fetchall()
        for row in rows:
            found[str(row["revision_id"])] = str(row["namespace"])
    return found


def tokenize(query: str) -> list[str]:
    """Split user input into plain word tokens; never pass raw FTS syntax."""
    return [match.group(0) for match in _TOKEN_RE.finditer(query) if match.group(0)]


def fts_query(query: str, *, exact_phrase: bool = False) -> str | None:
    """Build a safe FTS5 MATCH expression from quoted tokens."""
    stripped = query.strip()
    if not stripped:
        return None
    if exact_phrase:
        return '"' + stripped.replace('"', '""') + '"'
    quoted = _QUOTED_RE.search(stripped)
    if quoted is not None:
        # A caller-quoted fragment is treated as an exact phrase.
        return '"' + quoted.group(1).replace('"', '""') + '"'
    tokens = tokenize(stripped)
    if not tokens:
        return None
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _cursor_encode(offset: int, query_hash: str) -> str:
    payload = json.dumps({"offset": offset, "q": query_hash}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _cursor_decode(cursor: str, query_hash: str) -> int:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        offset = int(payload["offset"])
        stored_hash = str(payload["q"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid search cursor") from exc
    if not isinstance(offset, int) or offset < 0:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "invalid search cursor")
    if stored_hash != query_hash:
        raise ServiceError(ErrorCode.INVALID_ARGUMENT, "cursor does not match this query")
    return offset


def _row_to_candidate(row: sqlite3.Row) -> dict[str, Any]:
    tags_raw = row["tags"]
    tags: list[str] = []
    if tags_raw:
        try:
            parsed = json.loads(str(tags_raw))
            if isinstance(parsed, list):
                tags = [str(item) for item in parsed]
        except (TypeError, ValueError):
            tags = []
    scope_raw: dict[str, Any] = {}
    if row["scope"]:
        try:
            parsed_scope = json.loads(str(row["scope"]))
            if isinstance(parsed_scope, dict):
                scope_raw = parsed_scope
        except (TypeError, ValueError):
            scope_raw = {}
    rank = row["rank"]
    return {
        "entry_id": str(row["entry_id"]),
        "namespace": str(row["namespace"]),
        "revision_id": str(row["revision_id"]),
        "kind": Kind(str(row["kind"])),
        "lifecycle": Lifecycle(str(row["lifecycle"])),
        "evidence_class": EvidenceClass(str(row["evidence_class"])),
        "title": str(row["title"]),
        "claim": str(row["claim"]),
        "tags": tuple(tags),
        "scope": Scope.model_validate(scope_raw),
        "author_agent_id": str(row["author_agent_id"]),
        "author_root_id": str(row["author_root_id"]),
        "contributors": str(row["contributors"] or "[]"),
        "content_hash": str(row["content_hash"]),
        "conditions": row["conditions"],
        "expected_result": row["expected_result"],
        "limitations": row["limitations"],
        "valid_from": _parse_optional_instant(row["valid_from"]),
        "valid_until": _parse_optional_instant(row["valid_until"]),
        "semantic_hash": str(row["semantic_hash"] or row["content_hash"]),
        "applicability": str(row["applicability"] or "{}"),
        "created_at": parse_iso(str(row["created_at"])),
        "rank": float(rank) if rank is not None else None,
    }


class RetrievalManager:
    """Retrieval is ACL-first; ranking never widens visibility."""

    def __init__(
        self,
        config: Config,
        db: Database,
        *,
        clock: Callable[[], float],
        integrations: IntegrationRegistry | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self._clock = clock
        self.integrations = integrations if integrations is not None else IntegrationRegistry(config)

    def _now(self) -> datetime:
        return now_from(self._clock)

    # -- candidate gathering --------------------------------------------
    def _namespaces_for(self, session: SessionInfo, requested: str | None) -> list[str]:
        at = self._now()
        conn = self.db.connect()
        readable = readable_namespaces(conn, session.agent_id, at)
        if requested is not None:
            if requested not in readable:
                raise ServiceError(ErrorCode.FORBIDDEN, "not authorized to read the requested namespace")
            return [requested]
        return sorted(readable)

    def _compact_namespaces_from_readable(
        self,
        conn: sqlite3.Connection,
        readable: Mapping[str, Any],
        requested: str | None,
    ) -> list[str]:
        if requested is not None:
            if requested not in readable:
                raise ServiceError(ErrorCode.FORBIDDEN, "not authorized to read the requested namespace")
            return [requested]
        kinds = namespace_kinds(conn, readable)
        return sorted(namespace for namespace in readable if kinds.get(namespace) != PERSONAL_KIND)

    def _compact_namespaces_for(
        self, conn: sqlite3.Connection, session: SessionInfo, requested: str | None, at: datetime
    ) -> list[str]:
        readable = readable_namespaces(conn, session.agent_id, at)
        return self._compact_namespaces_from_readable(conn, readable, requested)

    def _weight(self, name: str) -> float:
        weights = self.config.retrieval.weights
        value = weights.get(name, weights.get(name.lower()))
        if value is None:
            defaults = {"R": 0.45, "A": 0.20, "E": 0.15, "I": 0.08, "F": 0.07, "U": 0.05}
            return defaults[name]
        return float(value)

    # -- identifier gating and document frequency ------------------------
    def _identifier_rare_limit(self, conn: sqlite3.Connection) -> int:
        cfg = self.config.retrieval
        factor = float(getattr(cfg, "identifier_rare_factor", 0.005))
        minimum = int(getattr(cfg, "identifier_rare_min", 8))
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM entries").fetchone()
            entries = int(row["n"]) if row is not None else 0
        except sqlite3.OperationalError:
            entries = 0
        return max(minimum, math.ceil(factor * max(1, entries)))

    @staticmethod
    def _fts_document_frequency(conn: sqlite3.Connection, token: str, rare_limit: int) -> int:
        """Bounded FTS5 phrase count used as DF fallback for unindexed rows.

        The subquery stops after ``rare_limit + 1`` hits, so common tokens do
        not force a full posting-list scan just to prove they are not rare.
        """
        match = _quoted_phrase_expression(token)
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM (SELECT 1 FROM entry_fts WHERE entry_fts MATCH ? LIMIT ?)",
                (match, rare_limit + 1),
            ).fetchone()
        except sqlite3.OperationalError:
            return 0
        return int(row["n"]) if row is not None else 0

    def _identifier_document_frequency(self, conn: sqlite3.Connection, token: str, rare_limit: int) -> int:
        table_df = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM entry_identifiers WHERE token = ?", (token,)
            ).fetchone()
            table_df = int(row["n"]) if row is not None else 0
        except sqlite3.OperationalError:
            table_df = 0
        if table_df > rare_limit:
            return table_df
        # Legacy or directly inserted rows may be missing from the identifier
        # table; the bounded FTS phrase count catches them without scanning the
        # whole corpus for common tokens.
        return max(table_df, self._fts_document_frequency(conn, token, rare_limit))

    def _distinctive_identifiers(self, conn: sqlite3.Connection, identifiers: set[str]) -> set[str]:
        if not identifiers:
            return set()
        rare_limit = self._identifier_rare_limit(conn)
        distinctive: set[str] = set()
        for token in sorted(identifiers):
            if self._identifier_document_frequency(conn, token, rare_limit) <= rare_limit:
                distinctive.add(token)
        return distinctive

    @staticmethod
    def _identifier_field_tokens(
        title: str | None, claim: str | None, conditions: str | None
    ) -> dict[str, str]:
        fields: dict[str, str] = {}
        for field_name, value in (
            ("conditions", conditions),
            ("claim", claim),
            ("title", title),
        ):
            if not value:
                continue
            for token in _identifier_tokens(value):
                fields[token] = field_name
        return fields

    def _sync_revision_identifiers(
        self,
        conn: sqlite3.Connection,
        entry_id: str,
        revision_id: str,
        title: str,
        claim: str,
        conditions: str | None,
    ) -> None:
        tokens = self._identifier_field_tokens(title, claim, conditions)
        if not tokens:
            return
        try:
            values = ",".join("(?, ?, ?, ?)" for _ in tokens)
            params: list[str] = []
            for token, field_name in sorted(tokens.items()):
                params.extend((token, revision_id, entry_id, field_name))
            conn.execute(
                "INSERT OR IGNORE INTO entry_identifiers "
                "(token, revision_id, entry_id, field) VALUES " + values,
                tuple(params),
            )
        except sqlite3.OperationalError:
            # Older schema-4 databases created before the identifier table was
            # appended still fall back to the bounded FTS DF lookup.
            return

    def _fetch_candidates(
        self,
        namespaces: list[str],
        query: str,
        *,
        exact_phrase: bool,
        limit: int,
        filters: SearchFilters,
        allowed_lifecycles: set[Lifecycle],
        version_override: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return a bounded candidate pool, SQL-filtered and ACL-safe.

        Rows come from ``discovery`` so pending proposals are discoverable
        alongside the published base. Canonical lifecycle, kind, tag, evidence,
        author, scope, and validity filters run in SQL before LIMIT so
        ineligible rows cannot crowd out eligible results.
        """
        if not namespaces:
            return {}
        placeholders = ",".join("?" for _ in namespaces)
        now_iso = iso(self._now())
        conn = self.db.connect()
        candidates: dict[str, dict[str, Any]] = {}
        select_columns = """
            e.entry_id, e.namespace, r.revision_id, r.kind, r.lifecycle,
            r.evidence_class, r.title, r.claim, r.conditions, r.expected_result,
            r.limitations, r.tags, r.scope, r.author_agent_id, r.author_root_id,
            r.contributors, r.content_hash, r.valid_from, r.valid_until, r.created_at,
            COALESCE(rp.semantic_hash, r.content_hash) AS semantic_hash,
            COALESCE(rp.applicability, '{}') AS applicability
        """
        if version_override is not None:
            # An exact, concrete version filter is an explicit historical lookup:
            # ancestors of that version remain discoverable after their hard
            # expiry while normal recall still removes them.
            validity = (
                "AND (r.valid_from IS NULL OR r.valid_from <= ?) "
                "AND (r.valid_until IS NULL OR r.valid_until > ? "
                "OR (d.version IS NOT NULL AND d.version = ?))"
            )
            validity_params: tuple[Any, ...] = (now_iso, now_iso, version_override)
        else:
            validity = (
                "AND (r.valid_from IS NULL OR r.valid_from <= ?) "
                "AND (r.valid_until IS NULL OR r.valid_until > ?)"
            )
            validity_params = (now_iso, now_iso)

        filter_clauses: list[str] = [f"d.namespace IN ({placeholders})"]
        filter_params: list[Any] = list(namespaces)
        if allowed_lifecycles:
            lifecycle_values = sorted(lifecycle.value for lifecycle in allowed_lifecycles)
            lifecycle_placeholders = ",".join("?" for _ in lifecycle_values)
            filter_clauses.append(f"r.lifecycle IN ({lifecycle_placeholders})")
            filter_params.extend(lifecycle_values)
        else:
            filter_clauses.append("0 = 1")
        if filters.kinds:
            kind_values = sorted(kind.value for kind in filters.kinds)
            kind_placeholders = ",".join("?" for _ in kind_values)
            filter_clauses.append(f"r.kind IN ({kind_placeholders})")
            filter_params.extend(kind_values)
        if filters.author_agent_id:
            filter_clauses.append("r.author_agent_id = ?")
            filter_params.append(filters.author_agent_id)
        for tag in filters.tags:
            filter_clauses.append("EXISTS (SELECT 1 FROM json_each(r.tags) je WHERE je.value = ?)")
            filter_params.append(tag)
        if filters.evidence_class is not None:
            floor = _EVIDENCE_STRENGTH[filters.evidence_class]
            allowed_evidence = sorted(
                evidence.value for evidence, strength in _EVIDENCE_STRENGTH.items() if strength >= floor
            )
            evidence_placeholders = ",".join("?" for _ in allowed_evidence)
            filter_clauses.append(f"r.evidence_class IN ({evidence_placeholders})")
            filter_params.extend(allowed_evidence)
        if not filters.scope.is_empty():
            for dimension in SCOPE_DIMENSIONS:
                wanted = getattr(filters.scope, dimension)
                if wanted is None:
                    continue
                filter_clauses.append(
                    f"(json_valid(r.scope) AND json_extract(r.scope, '$.{dimension}') IS NOT NULL "
                    f"AND lower(trim(CAST(json_extract(r.scope, '$.{dimension}') AS TEXT))) = ?)"
                )
                filter_params.append(str(wanted).strip().casefold())
        filter_sql = " AND ".join(filter_clauses)

        identifiers = _identifier_tokens(query)
        phrase = _extract_phrase(query, exact_phrase)
        distinctive = self._distinctive_identifiers(conn, identifiers)
        match: str | None
        if distinctive:
            match = _fts_distinctive_match(
                distinctive,
                exact_phrase=exact_phrase,
                stripped_query=" ".join(query.split()),
                phrase=phrase,
            )
        else:
            match = fts_query(query, exact_phrase=exact_phrase)
        fts_rows = 0
        fts_failed = False
        if match is not None:
            try:
                rows = conn.execute(
                    f"""
                    SELECT {select_columns}, bm25(entry_fts) AS rank
                    FROM entry_fts
                    JOIN entry_revisions r ON r.revision_id = entry_fts.revision_id
                    JOIN entries e ON e.entry_id = r.entry_id
                    JOIN discovery d ON d.revision_id = r.revision_id
                    LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                    WHERE entry_fts MATCH ? AND {filter_sql} {validity}
                    ORDER BY bm25(entry_fts), r.rowid
                    LIMIT ?
                    """,
                    (match, *filter_params, *validity_params, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
                fts_failed = True
            fts_rows = len(rows)
            for row in rows:
                revision_id = str(row["revision_id"])
                if revision_id not in candidates:
                    candidates[revision_id] = _row_to_candidate(row)

        needs_exact_lane = any(char in token for token in distinctive for char in "_.:/\\-")
        if distinctive and (fts_failed or fts_rows == 0 or needs_exact_lane):
            id_tokens = sorted(distinctive)
            id_placeholders = ",".join("?" for _ in id_tokens)
            try:
                rows = conn.execute(
                    f"""
                    SELECT {select_columns}, NULL AS rank
                    FROM entry_identifiers ei
                    JOIN entry_revisions r ON r.revision_id = ei.revision_id
                    JOIN entries e ON e.entry_id = r.entry_id
                    JOIN discovery d ON d.revision_id = r.revision_id
                    LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                    WHERE ei.token IN ({id_placeholders}) AND {filter_sql} {validity}
                    ORDER BY r.created_at DESC, r.rowid
                    LIMIT ?
                    """,
                    (*id_tokens, *filter_params, *validity_params, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                revision_id = str(row["revision_id"])
                if revision_id not in candidates:
                    candidates[revision_id] = _row_to_candidate(row)

        stripped = " ".join(query.split())
        run_like = bool(stripped) and (
            exact_phrase or phrase is not None or fts_failed or (fts_rows == 0 and not distinctive)
        )
        if run_like:
            terms: list[str] = []
            if distinctive:
                if phrase is not None:
                    terms.append(phrase)
                terms.extend(sorted(distinctive))
            else:
                terms = [stripped]
                if not exact_phrase:
                    for token in tokenize(stripped):
                        if len(token) >= 12 or any(char in token for char in "_.:/\\-"):
                            terms.append(token)
            unique_terms = list(dict.fromkeys(terms))[:_MAX_LIKE_TERMS]
            conditions = " OR ".join(
                "(r.title LIKE ? ESCAPE '\\' OR r.claim LIKE ? ESCAPE '\\')" for _ in unique_terms
            )
            params: list[Any] = []
            for term in unique_terms:
                pattern = like_pattern(term)
                params.extend((pattern, pattern))
            rows = conn.execute(
                f"""
                SELECT {select_columns}, NULL AS rank
                FROM discovery d
                JOIN entry_revisions r ON r.revision_id = d.revision_id
                JOIN entries e ON e.entry_id = d.entry_id
                LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                WHERE {filter_sql} {validity} AND ({conditions})
                ORDER BY r.created_at DESC, r.rowid
                LIMIT ?
                """,
                (*filter_params, *validity_params, *params, limit),
            ).fetchall()
            for row in rows:
                revision_id = str(row["revision_id"])
                if revision_id not in candidates:
                    candidates[revision_id] = _row_to_candidate(row)

        if not stripped:
            rows = conn.execute(
                f"""
                SELECT {select_columns}, NULL AS rank
                FROM discovery d
                JOIN entry_revisions r ON r.revision_id = d.revision_id
                JOIN entries e ON e.entry_id = d.entry_id
                LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                WHERE {filter_sql} {validity}
                ORDER BY r.created_at DESC, r.rowid
                LIMIT ?
                """,
                (*filter_params, *validity_params, limit),
            ).fetchall()
            for row in rows:
                revision_id = str(row["revision_id"])
                if revision_id not in candidates:
                    candidates[revision_id] = _row_to_candidate(row)
        if distinctive:
            for revision_id, candidate in list(candidates.items()):
                haystack = _identifier_text(
                    candidate.get("title"), candidate.get("claim"), candidate.get("conditions")
                )
                if not (distinctive & _identifier_tokens(haystack)):
                    candidates.pop(revision_id, None)
        return candidates

    # -- ranking ---------------------------------------------------------
    def _passes_filters(self, candidate: dict[str, Any], filters: SearchFilters) -> bool:
        if candidate["kind"] not in filters.kinds and filters.kinds:
            return False
        if filters.author_agent_id and candidate["author_agent_id"] != filters.author_agent_id:
            return False
        if filters.tags and not set(filters.tags).issubset(set(candidate["tags"])):
            return False
        if filters.evidence_class is not None:
            candidate_strength = _EVIDENCE_STRENGTH[candidate["evidence_class"]]
            if candidate_strength < _EVIDENCE_STRENGTH[filters.evidence_class]:
                return False
        return True

    @staticmethod
    def _applicability(candidate_scope: Scope, query_scope: Scope) -> int:
        """Scope applicability against the query, never against field count.

        0: the query is unconstrained, or the entry scope satisfies it.
        1: the entry leaves a required dimension unknown.
        2: the entry names a different value for a required dimension.

        Ranking never treats an unknown scope as universal applicability.
        Compatibility is enforced before ranking (see :meth:`_rank`), so only
        bucket 0 reaches the sort today; the buckets stay explicit so the
        ordering cannot silently drift back to a scope-field count.
        """
        if query_scope.is_empty() or candidate_scope.satisfies(query_scope):
            return 0
        if candidate_scope.is_empty():
            return 1
        return 2

    @staticmethod
    def _lifecycle_allowed(filters: SearchFilters, include_candidates: bool) -> set[Lifecycle]:
        if filters.lifecycle:
            return set(filters.lifecycle)
        allowed = {Lifecycle.PUBLISHED, Lifecycle.DISPUTED}
        if include_candidates:
            allowed.add(Lifecycle.CANDIDATE)
        return allowed

    def _contradictions_for(
        self,
        revision_ids: Iterable[str],
        *,
        readable: set[str] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, tuple[str, ...]]:
        """Batch provenance lookups for candidate revisions.

        One query covers the normal candidate pool; larger pools are split only
        to stay under SQLite's default bound-parameter limit. When ``readable``
        is supplied, contradiction IDs in unreadable namespaces are omitted.
        """
        unique = list(dict.fromkeys(revision_ids))
        found: dict[str, list[str]] = {revision_id: [] for revision_id in unique}
        if not unique:
            return {}
        connection = conn if conn is not None else self.db.connect()
        raw_pairs: list[tuple[str, str]] = []
        for start in range(0, len(unique), _CONTRADICTION_CHUNK):
            chunk = unique[start : start + _CONTRADICTION_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                f"""
                SELECT from_revision_id, to_revision_id FROM provenance_edges
                WHERE relation = 'contradicts'
                  AND (from_revision_id IN ({placeholders}) OR to_revision_id IN ({placeholders}))
                """,
                (*chunk, *chunk),
            ).fetchall()
            for row in rows:
                raw_pairs.append((str(row["from_revision_id"]), str(row["to_revision_id"])))
        namespaces: dict[str, str] = {}
        if readable is not None:
            referenced = [revision_id for pair in raw_pairs for revision_id in pair]
            namespaces = _revision_namespaces(connection, referenced)
        for left, right in raw_pairs:
            if left == right:
                continue
            if readable is not None:
                left_allowed = left in unique or namespaces.get(left) in readable
                right_allowed = right in unique or namespaces.get(right) in readable
            else:
                left_allowed = right_allowed = True
            if left in found and right_allowed and right not in found[left]:
                found[left].append(right)
            if right in found and left_allowed and left not in found[right]:
                found[right].append(left)
        return {revision_id: tuple(others) for revision_id, others in found.items()}

    def _rank(
        self,
        candidates: Iterable[dict[str, Any]],
        filters: SearchFilters,
        include_candidates: bool,
        *,
        query: str,
        readable: set[str] | None = None,
    ) -> list[SearchResult]:
        candidate_list = list(candidates)
        allowed = self._lifecycle_allowed(filters, include_candidates)
        compatible: list[tuple[dict[str, Any], int]] = []
        for candidate in candidate_list:
            lifecycle = candidate["lifecycle"]
            if lifecycle not in allowed:
                continue
            if not self._passes_filters(candidate, filters):
                continue
            bucket = self._applicability(candidate["scope"], filters.scope)
            if bucket != 0:
                # Unknown (1) or conflicting (2) scopes are excluded before
                # ranking: an unconstrained entry is not universally applicable
                # to a query that names a scope dimension.
                continue
            compatible.append((candidate, bucket))

        identifiers = _identifier_tokens(query)
        distinctive = self._distinctive_identifiers(self.db.connect(), identifiers) if identifiers else set()
        contradictions_by_revision = self._contradictions_for(
            (candidate["revision_id"] for candidate, _ in compatible),
            readable=readable,
        )
        by_entry: dict[str, dict[str, Any]] = {}
        applicability: dict[str, int] = {}
        results: list[SearchResult] = []
        for candidate, bucket in compatible:
            lifecycle = candidate["lifecycle"]
            contradictions = contradictions_by_revision.get(candidate["revision_id"], ())
            warnings: list[str] = []
            if contradictions:
                warnings.extend(f"contradicts revision {other}" for other in contradictions)
            if lifecycle == Lifecycle.DISPUTED:
                warnings.append("disputed: credible conflicting evidence exists")
            if lifecycle == Lifecycle.CANDIDATE:
                warnings.append("low trust: candidate has not been reviewed")
            by_entry[candidate["revision_id"]] = candidate
            applicability[candidate["revision_id"]] = bucket
            reasons: list[str] = []
            if lifecycle == Lifecycle.PUBLISHED:
                reasons.append("published")
            if not filters.scope.is_empty():
                reasons.append("scope matches query")
            if _exact_identifier_match(query, candidate, distinctive):
                reasons.append("exact identifier match")
            if candidate["rank"] is not None:
                reasons.append("fts match")
            if candidate["evidence_class"] is not EvidenceClass.UNVERIFIED:
                reasons.append(f"evidence: {candidate['evidence_class'].value}")
            if contradictions:
                reasons.append("contradiction visible")
            if lifecycle == Lifecycle.CANDIDATE:
                reasons.append("candidate low trust")
            results.append(
                SearchResult(
                    entry_id=candidate["entry_id"],
                    revision_id=candidate["revision_id"],
                    namespace=candidate["namespace"],
                    kind=candidate["kind"],
                    lifecycle=lifecycle,
                    evidence_class=candidate["evidence_class"],
                    title=candidate["title"],
                    claim=candidate["claim"],
                    tags=candidate["tags"],
                    scope=candidate["scope"],
                    score=-(candidate["rank"] or 0.0),
                    updated_at=candidate["created_at"],
                    low_trust=lifecycle == Lifecycle.CANDIDATE,
                    warnings=tuple(warnings),
                    contradictions=contradictions,
                    selection_reasons=_bounded_reasons(reasons),
                )
            )

        def bm25_key(revision_id: str) -> float:
            # bm25() is lower-is-better (negative); LIKE-only rows sort last.
            rank = by_entry[revision_id]["rank"]
            return float(rank) if rank is not None else float("inf")

        results.sort(
            key=lambda item: (
                _LIFECYCLE_RANK.get(item.lifecycle, 9),
                applicability[item.revision_id],
                bm25_key(item.revision_id),
                -_EVIDENCE_STRENGTH[item.evidence_class],
                -(item.updated_at.timestamp() if item.updated_at is not None else 0.0),
            )
        )

        kept: list[SearchResult] = []
        seen: dict[str, SearchResult] = {}
        for item in results:
            candidate = by_entry[item.revision_id]
            valid_from = candidate.get("valid_from")
            valid_until = candidate.get("valid_until")
            lineage_key = json.dumps(
                {
                    "namespace": candidate["namespace"],
                    "lifecycle": item.lifecycle.value,
                    "kind": candidate["kind"].value,
                    "applicability": candidate.get("applicability", "{}"),
                    "claim": " ".join(item.claim.split()).casefold(),
                    "scope": candidate["scope"].model_dump(exclude_none=True),
                    "conditions": " ".join((candidate.get("conditions") or "").split()).casefold(),
                    "expected_result": " ".join((candidate.get("expected_result") or "").split()).casefold(),
                    "limitations": " ".join((candidate.get("limitations") or "").split()).casefold(),
                    "valid_from": valid_from.isoformat() if valid_from is not None else "",
                    "valid_until": valid_until.isoformat() if valid_until is not None else "",
                },
                sort_keys=True,
            )
            if lineage_key in seen and not item.contradictions and item.lifecycle is not Lifecycle.DISPUTED:
                primary = seen[lineage_key]
                note = f"duplicate lineage merged into {primary.entry_id}"
                updated = primary.model_copy(
                    update={
                        "warnings": (*primary.warnings, note),
                        "selection_reasons": _bounded_reasons(
                            (*primary.selection_reasons, "duplicate lineage merged")
                        ),
                    }
                )
                seen[lineage_key] = updated
                index = next(
                    (idx for idx, existing in enumerate(kept) if existing.revision_id == primary.revision_id),
                    None,
                )
                if index is not None:
                    kept[index] = updated
                continue
            seen[lineage_key] = item
            kept.append(item)
        return kept

    # -- public search ---------------------------------------------------
    @staticmethod
    def _rrf(rank: int) -> float:
        return 1.0 / (_RRF_K + rank)

    def _readable_for(self, session: SessionInfo) -> set[str]:
        conn = self.db.connect()
        return set(readable_namespaces(conn, session.agent_id, self._now()))

    def _hydrate_vector_hits(
        self,
        hits: Iterable[VectorHit],
        *,
        filters: SearchFilters,
        include_candidates: bool,
        readable: set[str],
        query: str,
    ) -> list[SearchResult]:
        ordered = list(hits)
        revision_ids = list(dict.fromkeys(hit.revision_id for hit in ordered))
        if not revision_ids:
            return []
        placeholders = ",".join("?" for _ in revision_ids)
        conn = self.db.connect()
        rows = conn.execute(
            f"""
            SELECT e.entry_id, e.namespace, e.current_revision_id, r.revision_id, r.kind,
                   r.lifecycle, r.evidence_class, r.title, r.claim, r.conditions,
                   r.expected_result, r.limitations, r.tags, r.scope,
                   r.author_agent_id, r.author_root_id, r.contributors, r.content_hash,
                   r.valid_from, r.valid_until, r.created_at, NULL AS rank,
                   COALESCE(rp.semantic_hash, r.content_hash) AS semantic_hash,
                   COALESCE(rp.applicability, '{{}}') AS applicability
            FROM entry_revisions r
            JOIN entries e ON e.entry_id = r.entry_id
            LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
            WHERE r.revision_id IN ({placeholders})
            """,
            tuple(revision_ids),
        ).fetchall()
        by_revision = {str(row["revision_id"]): row for row in rows}
        allowed = self._lifecycle_allowed(filters, include_candidates)
        accepted: list[tuple[dict[str, Any], VectorHit]] = []
        at = self._now()
        for hit in ordered:
            row = by_revision.get(hit.revision_id)
            if row is None:
                continue
            if not _in_valid_window(row["valid_from"], row["valid_until"], at):
                continue
            # The canonical row is authoritative; a payload that disagrees with
            # SQLite is treated as a malformed point.
            if str(row["entry_id"]) != hit.entry_id:
                continue
            namespace = str(row["namespace"])
            if namespace not in readable:
                continue
            if str(row["revision_id"]) != str(row["current_revision_id"]):
                continue
            candidate = _row_to_candidate(row)
            if candidate["lifecycle"] not in allowed:
                continue
            if not self._passes_filters(candidate, filters):
                continue
            if self._applicability(candidate["scope"], filters.scope) != 0:
                continue
            accepted.append((candidate, hit))

        contradictions_by_revision = self._contradictions_for(
            (candidate["revision_id"] for candidate, _hit in accepted),
            readable=readable,
        )
        results: list[SearchResult] = []
        seen: set[str] = set()
        for candidate, _hit in accepted:
            if candidate["entry_id"] in seen:
                continue
            seen.add(candidate["entry_id"])
            lifecycle = candidate["lifecycle"]
            contradictions = contradictions_by_revision.get(candidate["revision_id"], ())
            warnings: list[str] = ["semantic match"]
            warnings.extend(f"contradicts revision {other}" for other in contradictions)
            if lifecycle == Lifecycle.DISPUTED:
                warnings.append("disputed: credible conflicting evidence exists")
            if lifecycle == Lifecycle.CANDIDATE:
                warnings.append("low trust: candidate has not been reviewed")
            reasons: list[str] = ["semantic match"]
            if lifecycle == Lifecycle.PUBLISHED:
                reasons.append("published")
            if not filters.scope.is_empty():
                reasons.append("scope matches query")
            if _exact_identifier_match(query, candidate):
                reasons.append("exact identifier match")
            if candidate["evidence_class"] is not EvidenceClass.UNVERIFIED:
                reasons.append(f"evidence: {candidate['evidence_class'].value}")
            if contradictions:
                reasons.append("contradiction visible")
            if lifecycle == Lifecycle.CANDIDATE:
                reasons.append("candidate low trust")
            results.append(
                SearchResult(
                    entry_id=candidate["entry_id"],
                    revision_id=candidate["revision_id"],
                    namespace=candidate["namespace"],
                    kind=candidate["kind"],
                    lifecycle=lifecycle,
                    evidence_class=candidate["evidence_class"],
                    title=candidate["title"],
                    claim=candidate["claim"],
                    tags=candidate["tags"],
                    scope=candidate["scope"],
                    score=0.0,
                    updated_at=candidate["created_at"],
                    low_trust=lifecycle == Lifecycle.CANDIDATE,
                    warnings=tuple(warnings),
                    contradictions=contradictions,
                    selection_reasons=_bounded_reasons(reasons),
                )
            )
        return results

    def _semantic_merge(
        self,
        *,
        session: SessionInfo,
        namespaces: list[str],
        query: str,
        filters: SearchFilters,
        include_candidates: bool,
        ranked: list[SearchResult],
        max_results: int,
    ) -> tuple[list[SearchResult], dict[str, Any]]:
        """Merge lexical and vector candidates. Returns a warning on skip."""
        meta: dict[str, Any] = {
            "retrieval_backend": "fts5",
            "semantic_used": False,
            "reranked": False,
            "index_generation": None,
            "warnings": (),
        }
        if not self.integrations.enabled:
            return ranked, meta
        vector = self.integrations.vector
        if self.config.integrations.vector.backend != "none" and not vector.available:
            meta.update(
                {
                    "retrieval_backend": "fts5",
                    "semantic_used": False,
                    "warnings": (
                        "semantic index unavailable: run knowlageMCP-gatewayctl integrations reindex",
                    ),
                }
            )
            return ranked, meta
        if not self.config.integrations.vector.hybrid:
            return ranked, meta
        embedding = self.integrations.embedding
        if not embedding.available or not vector.available:
            return ranked, meta

        vectors = embedding.embed([query])
        if not vectors:
            raise ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "embedding returned no vector")
        vector_values = list(vectors[0])
        expected = int(self.config.integrations.vector.vector_size)
        if len(vector_values) != expected:
            raise ServiceError(
                ErrorCode.BACKEND_UNAVAILABLE,
                "embedding dimension does not match the vector index",
            )
        readable = self._readable_for(session)
        names = [namespace for namespace in namespaces if namespace in readable]
        if not names:
            return ranked, meta
        limit = min(max(self.config.integrations.vector.top_k, 4 * max_results), 100)
        hits = vector.search(
            vector_values,
            limit=limit,
            namespaces=names,
            allow_candidates=include_candidates,
        )
        vector_results = self._hydrate_vector_hits(
            hits,
            filters=filters,
            include_candidates=include_candidates,
            readable=readable,
            query=query,
        )
        if not vector_results:
            meta.update(
                {
                    "retrieval_backend": "hybrid",
                    "semantic_used": True,
                    "index_generation": vector.generation_id or None,
                }
            )
            return ranked, meta

        lexical_by_id = {result.entry_id: result for result in ranked}
        lexical_rank = {result.entry_id: index for index, result in enumerate(ranked)}
        vector_by_id = {result.entry_id: result for result in vector_results}
        vector_rank = {result.entry_id: index for index, result in enumerate(vector_results)}
        merged_ids = set(lexical_by_id) | set(vector_by_id)

        def fused_score(entry_id: str) -> float:
            score = 0.0
            if entry_id in lexical_rank:
                score += self._rrf(lexical_rank[entry_id] + 1)
            if entry_id in vector_rank:
                score += self._rrf(vector_rank[entry_id] + 1)
            return score

        ordered_ids = sorted(
            merged_ids,
            key=lambda entry_id: (
                -fused_score(entry_id),
                lexical_rank.get(entry_id, _MAX_CANDIDATE_POOL + 1),
                vector_rank.get(entry_id, _MAX_CANDIDATE_POOL + 1),
                entry_id,
            ),
        )
        merged: list[SearchResult] = []
        for entry_id in ordered_ids:
            result = lexical_by_id.get(entry_id)
            if result is None:
                result = vector_by_id[entry_id].model_copy(update={"score": fused_score(entry_id)})
            merged.append(result)

        reranker = self.integrations.reranker
        reranked = False
        if reranker.available:
            top_n = max(1, self.config.integrations.reranker.top_n)
            head = merged[:top_n]
            tail = merged[top_n:]
            candidates = [
                RerankCandidate(
                    entry_id=result.entry_id,
                    revision_id=result.revision_id,
                    title=result.title,
                    claim=result.claim,
                    scope=result.scope.model_dump(exclude_none=True),
                    evidence_class=result.evidence_class.value,
                    tags=tuple(result.tags),
                )
                for result in head
            ]
            order = reranker.rerank(query, candidates, top_n)
            allowed_ids = {candidate.entry_id for candidate in candidates}
            by_id = {result.entry_id: result for result in head}
            reordered: list[SearchResult] = []
            seen: set[str] = set()
            for entry_id in order:
                # A reranker reorders the authorized set only. Unknown ids and
                # duplicates are ignored; it can never add or remove an entry.
                if entry_id in allowed_ids and entry_id in by_id and entry_id not in seen:
                    reordered.append(by_id[entry_id])
                    seen.add(entry_id)
            for result in head:
                if result.entry_id not in seen:
                    reordered.append(result)
            merged = reordered + tail
            reranked = True

        meta.update(
            {
                "retrieval_backend": "hybrid",
                "semantic_used": True,
                "reranked": reranked,
                "index_generation": vector.generation_id or None,
            }
        )
        return merged, meta

    def _run_search(
        self,
        namespaces: list[str],
        query: str,
        filters: SearchFilters,
        *,
        max_results: int,
        max_bytes: int,
        cursor: str | None,
        include_candidates: bool,
        session: SessionInfo | None = None,
        semantic: bool = False,
    ) -> SearchResponse:
        query_hash = hashlib.sha256(
            json.dumps(
                {
                    "q": query,
                    "filters": filters.model_dump(mode="json"),
                    "namespaces": namespaces,
                    "max_results": max_results,
                    "max_bytes": max_bytes,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        offset = _cursor_decode(cursor, query_hash) if cursor else 0
        # Bounded over-fetch: rank a small multiple of the requested window,
        # never unbounded, so the N+1-free ranking stays cheap on large corpora.
        candidate_limit = min(
            _MAX_CANDIDATE_POOL,
            max(max_results * 4, offset + max_results),
        )
        requested_version = filters.scope.version
        version_override = (
            str(requested_version).strip().casefold()
            if requested_version is not None and str(requested_version).strip()
            else None
        )
        allowed_lifecycles = self._lifecycle_allowed(filters, include_candidates)
        readable = None if session is None else self._readable_for(session)
        candidates = self._fetch_candidates(
            namespaces,
            query,
            exact_phrase=filters.exact_phrase,
            limit=candidate_limit,
            filters=filters,
            allowed_lifecycles=allowed_lifecycles,
            version_override=version_override,
        )
        ranked = self._rank(
            candidates.values(),
            filters,
            include_candidates,
            query=query,
            readable=readable,
        )
        metadata: dict[str, Any] = {}
        if semantic and session is not None and query.strip():
            try:
                ranked, metadata = self._semantic_merge(
                    session=session,
                    namespaces=namespaces,
                    query=query,
                    filters=filters,
                    include_candidates=include_candidates,
                    ranked=ranked,
                    max_results=max_results,
                )
            except ServiceError as exc:
                metadata = {"warnings": (f"semantic backend unavailable: {exc.code.value}",)}
            except Exception:
                metadata = {"warnings": ("semantic backend unavailable: INTERNAL",)}
        total = len(ranked)
        if offset > total:
            offset = total
        window = ranked[offset : offset + max_results]
        selected: list[SearchResult] = []
        approx_bytes = 0
        truncated = False
        for item in window:
            size = len(item.model_dump_json().encode("utf-8"))
            if approx_bytes + size > max_bytes:
                truncated = True
                break
            selected.append(item)
            approx_bytes += size
        consumed = offset + len(selected)
        next_cursor = None
        if consumed < total and consumed > offset:
            next_cursor = _cursor_encode(consumed, query_hash)
            truncated = True
        elif consumed < total:
            # Not even one whole result fits the byte budget; do not emit a
            # cursor that cannot make progress. Callers may retry with a larger
            # budget or a narrower query.
            truncated = True
        return _with_token_estimate(
            SearchResponse(
                results=tuple(selected),
                total=total,
                truncated=truncated,
                next_cursor=next_cursor,
                approx_bytes=approx_bytes,
                **metadata,
            )
        )

    def search(self, session: SessionInfo, request: SearchRequest) -> SearchResponse:
        filters = request.filters
        namespaces = self._namespaces_for(session, filters.namespace)
        max_results = min(
            request.max_results or self.config.limits.search_default_results,
            self.config.limits.search_max_results,
        )
        max_bytes = min(
            request.max_bytes or self.config.limits.search_default_bytes,
            self.config.limits.search_max_bytes,
        )
        include_candidates = (
            self.config.retrieval.include_candidates
            if filters.include_candidates is None
            else filters.include_candidates
        )
        return self._run_search(
            namespaces,
            request.query,
            filters,
            max_results=max_results,
            max_bytes=max_bytes,
            cursor=request.cursor,
            include_candidates=include_candidates,
            session=session,
            semantic=True,
        )

    def admin_search(
        self,
        query: str,
        *,
        namespace: str | None = None,
        max_results: int | None = None,
    ) -> SearchResponse:
        conn = self.db.connect()
        if namespace is not None:
            namespaces = [namespace]
        else:
            namespaces = [str(row["name"]) for row in conn.execute("SELECT name FROM namespaces").fetchall()]
        return self._run_search(
            namespaces,
            query,
            SearchFilters(include_candidates=True),
            max_results=max_results or self.config.limits.search_max_results,
            max_bytes=self.config.limits.search_max_bytes,
            cursor=None,
            include_candidates=True,
        )

    # -- compact retrieval (Phase C) -------------------------------------
    @staticmethod
    def _compact_select() -> str:
        return """
            r.revision_id, r.entry_id, d.namespace, d.slot, r.kind, r.title, r.claim,
            r.conditions, r.expected_result, r.limitations, r.tags, r.scope,
            r.author_agent_id, r.author_root_id, r.contributors, r.source_role,
            r.observed_at, r.valid_from, r.valid_until, r.last_verified_at, r.created_at,
            r.lifecycle, r.evidence_class, r.content_hash,
            COALESCE(rp.applicability, '{}') AS applicability,
            COALESCE(rp.importance, 3) AS importance,
            COALESCE(rp.scope_mode, 'exact') AS scope_mode,
            rp.review_after,
            COALESCE(rp.semantic_hash, r.content_hash) AS semantic_hash,
            (SELECT COUNT(*) FROM evidence_objects ev WHERE ev.revision_id = r.revision_id)
                AS evidence_count
        """

    @staticmethod
    def _compact_from() -> str:
        return """
            FROM discovery d
            JOIN entry_revisions r ON r.revision_id = d.revision_id
            JOIN entries e ON e.entry_id = d.entry_id
            LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
        """

    def _compact_sql_where(
        self,
        namespaces: Sequence[str],
        lifecycles: Iterable[Lifecycle],
        filters: SearchFilters,
        scope_match: ScopeMatch,
        at_iso: str,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not namespaces:
            return "0 = 1", []
        placeholders = ",".join("?" for _ in namespaces)
        clauses.append(f"d.namespace IN ({placeholders})")
        params.extend(namespaces)
        lifecycle_values = sorted(lifecycle.value for lifecycle in set(lifecycles))
        if lifecycle_values:
            lc_placeholders = ",".join("?" for _ in lifecycle_values)
            clauses.append(f"r.lifecycle IN ({lc_placeholders})")
            params.extend(lifecycle_values)
        else:
            clauses.append("0 = 1")
        clauses.append("(d.valid_from IS NULL OR d.valid_from <= ?)")
        params.append(at_iso)
        clauses.append("(d.valid_until IS NULL OR d.valid_until > ?)")
        params.append(at_iso)
        if filters.kinds:
            kind_values = sorted(kind.value for kind in filters.kinds)
            kind_placeholders = ",".join("?" for _ in kind_values)
            clauses.append(f"r.kind IN ({kind_placeholders})")
            params.extend(kind_values)
        if filters.author_agent_id:
            clauses.append("r.author_agent_id = ?")
            params.append(filters.author_agent_id)
        for tag in filters.tags:
            clauses.append("EXISTS (SELECT 1 FROM json_each(r.tags) je WHERE je.value = ?)")
            params.append(tag)
        if filters.evidence_class is not None:
            floor = _EVIDENCE_STRENGTH[filters.evidence_class]
            allowed_evidence = sorted(
                evidence.value for evidence, strength in _EVIDENCE_STRENGTH.items() if strength >= floor
            )
            ev_placeholders = ",".join("?" for _ in allowed_evidence)
            clauses.append(f"r.evidence_class IN ({ev_placeholders})")
            params.extend(allowed_evidence)
        query_scope = filters.scope
        for dimension in SCOPE_DIMENSIONS:
            raw = getattr(query_scope, dimension)
            if raw is None or not str(raw).strip():
                continue
            column = "commit_ref" if dimension == "commit" else dimension
            sql_norm = str(raw).strip().casefold()
            if scope_match is ScopeMatch.STRICT:
                clauses.append(f"d.{column} = ?")
                params.append(sql_norm)
            elif scope_match is ScopeMatch.APPLICABLE:
                clauses.append(
                    f"(d.{column} = ? OR (CASE WHEN json_valid(rp.applicability) THEN "
                    "EXISTS (SELECT 1 FROM json_each(rp.applicability, '$.applies_all') je "
                    "WHERE je.value = ?) ELSE 0 END))"
                )
                params.extend((sql_norm, dimension))
            else:
                clauses.append(f"(d.{column} IS NULL OR d.{column} = ?)")
                params.append(sql_norm)
        return " AND ".join(clauses), params

    def _compact_allowed_lifecycles(
        self, filters: SearchFilters, *, include_candidates: bool
    ) -> set[Lifecycle]:
        if filters.lifecycle:
            return set(filters.lifecycle)
        allowed = {Lifecycle.PUBLISHED, Lifecycle.DISPUTED}
        if include_candidates:
            allowed.add(Lifecycle.CANDIDATE)
        return allowed

    def _compact_lanes(self, allowed: set[Lifecycle]) -> list[list[Lifecycle]]:
        lanes: list[list[Lifecycle]] = []
        base: list[Lifecycle] = []
        for lifecycle in (Lifecycle.PUBLISHED, Lifecycle.DISPUTED):
            if lifecycle in allowed:
                base.append(lifecycle)
        if base:
            lanes.append(base)
        if Lifecycle.CANDIDATE in allowed:
            lanes.append([Lifecycle.CANDIDATE])
        return lanes

    def _gather_lexical_compact(
        self,
        conn: sqlite3.Connection,
        namespaces: Sequence[str],
        query: str,
        filters: SearchFilters,
        scope_match: ScopeMatch,
        lifecycles: set[Lifecycle],
        *,
        pool_limit: int,
        at: datetime,
    ) -> tuple[dict[str, _CompactCandidate], dict[str, Any]]:
        meta: dict[str, Any] = {
            "incomplete": False,
            "incomplete_reason": None,
            "warnings": [],
        }
        if not namespaces:
            return {}, meta
        stripped = " ".join(query.split())
        identifiers = _identifier_tokens(query)
        meaningful = _meaningful_tokens(query)
        if stripped and not meaningful and not identifiers:
            return {}, meta
        phrase = _extract_phrase(query, filters.exact_phrase)
        distinctive = self._distinctive_identifiers(conn, identifiers)
        meta["distinctive_identifiers"] = tuple(sorted(distinctive))
        meta["meaningful_tokens"] = tuple(dict.fromkeys(meaningful))
        at_iso = iso(at)
        lanes = self._compact_lanes(lifecycles)
        candidates: dict[str, _CompactCandidate] = {}
        select_sql = self._compact_select()
        from_sql = self._compact_from()

        def add_row(row: sqlite3.Row, lane_channel: str) -> None:
            rank_value = row["rank"]
            bm25 = None if rank_value is None else float(rank_value)
            candidate = _row_compact_candidate(row, bm25=bm25)
            existing = candidates.get(candidate.revision_id)
            if existing is None:
                candidate.channels.add(lane_channel)
                candidates[candidate.revision_id] = candidate
            else:
                existing.channels.add(lane_channel)
                if bm25 is not None and (existing.bm25 is None or bm25 < existing.bm25):
                    existing.bm25 = bm25

        fts_total = 0
        fts_failed = False
        if not stripped:
            for lane in lanes:
                where_sql, where_params = self._compact_sql_where(
                    namespaces, lane, filters, scope_match, at_iso
                )
                rows = conn.execute(
                    f"""
                    SELECT {select_sql}, NULL AS rank
                    {from_sql}
                    WHERE {where_sql}
                    ORDER BY r.created_at DESC, r.revision_id DESC
                    LIMIT ?
                    """,
                    (*where_params, pool_limit + 1),
                ).fetchall()
                if len(rows) > pool_limit:
                    meta["incomplete"] = True
                    meta["incomplete_reason"] = "candidate pool limit reached"
                    rows = rows[:pool_limit]
                for row in rows:
                    add_row(row, "lexical")
        else:
            match: str | None
            if distinctive:
                match = _fts_distinctive_match(
                    distinctive,
                    exact_phrase=filters.exact_phrase,
                    stripped_query=stripped,
                    phrase=phrase,
                )
            else:
                match = fts_query(stripped, exact_phrase=filters.exact_phrase)
            bm25_expr = "bm25(entry_fts, 0.0, 0.0, 4.0, 1.5, 1.0, 0.75)"
            if match is not None:
                for lane in lanes:
                    where_sql, where_params = self._compact_sql_where(
                        namespaces, lane, filters, scope_match, at_iso
                    )
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT {select_sql}, {bm25_expr} AS rank
                            FROM entry_fts
                            JOIN discovery d ON d.revision_id = entry_fts.revision_id
                            JOIN entry_revisions r ON r.revision_id = d.revision_id
                            JOIN entries e ON e.entry_id = d.entry_id
                            LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                            WHERE entry_fts MATCH ? AND {where_sql}
                            ORDER BY {bm25_expr}
                            LIMIT ?
                            """,
                            (match, *where_params, pool_limit + 1),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                        fts_failed = True
                    fts_total += len(rows)
                    if len(rows) > pool_limit:
                        meta["incomplete"] = True
                        meta["incomplete_reason"] = "candidate pool limit reached"
                        rows = rows[:pool_limit]
                    for row in rows:
                        add_row(row, "lexical")

            # Exact identifier lane backed by the indexed identifier table.
            # It is consulted when FTS found nothing, failed, or the token has
            # punctuation that the FTS tokenizer may split. Legacy or directly
            # inserted rows are still covered by the FTS phrase match above;
            # the post-filter below never trusts tags.
            needs_exact_lane = any(char in token for token in distinctive for char in "_.:/\\-")
            if distinctive and (fts_failed or fts_total == 0 or needs_exact_lane):
                id_tokens = sorted(distinctive)
                id_placeholders = ",".join("?" for _ in id_tokens)
                for lane in lanes:
                    where_sql, where_params = self._compact_sql_where(
                        namespaces, lane, filters, scope_match, at_iso
                    )
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT {select_sql}, NULL AS rank
                            {from_sql}
                            JOIN entry_identifiers ei ON ei.revision_id = r.revision_id
                            WHERE ei.token IN ({id_placeholders})
                            AND {where_sql}
                            ORDER BY r.created_at DESC, r.revision_id DESC
                            LIMIT ?
                            """,
                            (*id_tokens, *where_params, pool_limit + 1),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    if len(rows) > pool_limit:
                        meta["incomplete"] = True
                        meta["incomplete_reason"] = "candidate pool limit reached"
                        rows = rows[:pool_limit]
                    for row in rows:
                        add_row(row, "identifier")

            run_like = bool(phrase is not None or fts_failed or (fts_total == 0 and not distinctive))
            if run_like:
                terms: list[str] = []
                if distinctive:
                    if phrase is not None:
                        terms.append(phrase)
                    terms.extend(sorted(distinctive))
                else:
                    if phrase is not None:
                        terms.append(phrase)
                    if identifiers:
                        terms.extend(sorted(identifiers))
                    if fts_failed or fts_total == 0:
                        terms.extend(meaningful)
                if not terms:
                    terms.append(stripped)
                unique_terms = list(dict.fromkeys(terms))[:_MAX_LIKE_TERMS]
                if distinctive:
                    like_conditions = " OR ".join(
                        "(r.title LIKE ? ESCAPE '\\' OR r.claim LIKE ? ESCAPE '\\' "
                        "OR COALESCE(r.conditions, '') LIKE ? ESCAPE '\\')"
                        for _ in unique_terms
                    )
                    fields_per_term = 3
                else:
                    like_conditions = " OR ".join(
                        "(r.title LIKE ? ESCAPE '\\' OR r.claim LIKE ? ESCAPE '\\' "
                        "OR COALESCE(r.conditions, '') LIKE ? ESCAPE '\\' "
                        "OR r.tags LIKE ? ESCAPE '\\')"
                        for _ in unique_terms
                    )
                    fields_per_term = 4
                like_params: list[Any] = []
                for term in unique_terms:
                    pattern = like_pattern(term)
                    like_params.extend([pattern] * fields_per_term)
                for lane in lanes:
                    where_sql, where_params = self._compact_sql_where(
                        namespaces, lane, filters, scope_match, at_iso
                    )
                    rows = conn.execute(
                        f"""
                        SELECT {select_sql}, NULL AS rank
                        {from_sql}
                        WHERE {where_sql} AND ({like_conditions})
                        ORDER BY r.created_at DESC, r.revision_id DESC
                        LIMIT ?
                        """,
                        (*where_params, *like_params, pool_limit + 1),
                    ).fetchall()
                    if len(rows) > pool_limit:
                        meta["incomplete"] = True
                        meta["incomplete_reason"] = "candidate pool limit reached"
                        rows = rows[:pool_limit]
                    for row in rows:
                        add_row(row, "lexical")
        run_alias = bool(stripped and (meaningful or identifiers)) and (not distinctive or not candidates)
        if run_alias:
            alias_terms = (
                list(dict.fromkeys(sorted(distinctive)))
                if distinctive
                else list(dict.fromkeys([*identifiers, *meaningful]))[:4]
            )[:4]
            if alias_terms:
                alias_patterns = [like_pattern(term) for term in alias_terms]
                alias_clauses = " OR ".join(
                    "(lower(t.slug) LIKE lower(?) ESCAPE '\\' "
                    "OR lower(t.display_name) LIKE lower(?) ESCAPE '\\' "
                    "OR EXISTS (SELECT 1 FROM json_each(t.aliases) je "
                    "WHERE lower(je.value) LIKE lower(?) ESCAPE '\\'))"
                    for _ in alias_terms
                )
                alias_params: list[Any] = []
                for pattern in alias_patterns:
                    alias_params.extend((pattern, pattern, pattern))
                namespace_placeholders = ",".join("?" for _ in namespaces)
                topic_rows = conn.execute(
                    f"""
                    SELECT t.topic_id
                    FROM topics t
                    WHERE t.namespace IN ({namespace_placeholders}) AND ({alias_clauses})
                    LIMIT ?
                    """,
                    (*namespaces, *alias_params, pool_limit),
                ).fetchall()
                matched_topic_ids = [str(row["topic_id"]) for row in topic_rows]
                if matched_topic_ids:
                    topic_placeholders = ",".join("?" for _ in matched_topic_ids)
                    for lane in lanes:
                        where_sql, where_params = self._compact_sql_where(
                            namespaces, lane, filters, scope_match, at_iso
                        )
                        rows = conn.execute(
                            f"""
                            SELECT {select_sql}, NULL AS rank
                            FROM topics t
                            JOIN revision_topics rt ON rt.topic_id = t.topic_id
                            JOIN discovery d ON d.revision_id = rt.revision_id
                            JOIN entry_revisions r ON r.revision_id = d.revision_id
                            JOIN entries e ON e.entry_id = d.entry_id
                            LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id
                            WHERE t.topic_id IN ({topic_placeholders})
                              AND t.namespace = d.namespace AND {where_sql}
                            LIMIT ?
                            """,
                            (*matched_topic_ids, *where_params, pool_limit + 1),
                        ).fetchall()
                        if len(rows) > pool_limit:
                            meta["incomplete"] = True
                            meta["incomplete_reason"] = "candidate pool limit reached"
                            rows = rows[:pool_limit]
                        for row in rows:
                            add_row(row, "alias")
        if distinctive:
            for revision_id, candidate in list(candidates.items()):
                if "alias" in candidate.channels:
                    continue
                haystack_ids = _identifier_tokens(_identifier_haystack(candidate))
                if not (distinctive & haystack_ids):
                    candidates.pop(revision_id, None)
        return candidates, meta

    def _candidate_eligible(
        self,
        candidate: _CompactCandidate,
        filters: SearchFilters,
        scope_match: ScopeMatch,
        readable: set[str],
        allowed_lifecycles: set[Lifecycle],
        at: datetime,
    ) -> ApplicabilityMatch | None:
        if candidate.namespace not in readable:
            return None
        if filters.namespace is not None and candidate.namespace != filters.namespace:
            return None
        if candidate.lifecycle not in allowed_lifecycles:
            return None
        if filters.kinds and candidate.kind not in filters.kinds:
            return None
        if filters.author_agent_id and candidate.author_agent_id != filters.author_agent_id:
            return None
        if filters.tags and not set(filters.tags).issubset(set(candidate.tags)):
            return None
        if filters.evidence_class is not None and (
            _EVIDENCE_STRENGTH[candidate.evidence_class] < _EVIDENCE_STRENGTH[filters.evidence_class]
        ):
            return None
        if not _in_valid_window(candidate.valid_from, candidate.valid_until, at):
            return None
        matched = match_applicability(candidate.applicability, filters.scope, mode=scope_match)
        if not matched.included:
            return None
        return matched

    def _compact_semantic_channel(
        self,
        session: SessionInfo,
        namespaces: Sequence[str],
        query: str,
        filters: SearchFilters,
        scope_match: ScopeMatch,
        lifecycles: set[Lifecycle],
        readable: set[str],
        *,
        max_results: int,
        at: datetime,
    ) -> tuple[list[_CompactCandidate], dict[str, Any]]:
        meta: dict[str, Any] = {
            "retrieval_backend": "fts5",
            "semantic_used": False,
            "reranked": False,
            "index_generation": None,
            "warnings": [],
        }
        if not query.strip() or not namespaces:
            return [], meta
        if not _meaningful_tokens(query) and not _identifier_tokens(query):
            return [], meta
        if not self.integrations.enabled:
            return [], meta
        if self.config.integrations.vector.backend == "none":
            return [], meta
        if not self.config.integrations.vector.hybrid:
            return [], meta
        vector = self.integrations.vector
        embedding = self.integrations.embedding
        if not vector.available or not embedding.available:
            meta["warnings"] = ["semantic index unavailable: run knowlageMCP-gatewayctl integrations reindex"]
            return [], meta
        try:
            vectors = embedding.embed([query])
            if not vectors:
                raise ServiceError(ErrorCode.BACKEND_UNAVAILABLE, "embedding returned no vector")
            vector_values = list(vectors[0])
            expected = int(self.config.integrations.vector.vector_size)
            if len(vector_values) != expected:
                raise ServiceError(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    "embedding dimension does not match the vector index",
                )
            limit = min(
                max(self.config.integrations.vector.top_k, 4 * max_results),
                100,
            )
            hits = vector.search(
                vector_values,
                limit=limit,
                namespaces=list(namespaces),
                allow_candidates=bool(Lifecycle.CANDIDATE in lifecycles),
            )
        except ServiceError as exc:
            meta["warnings"] = [f"semantic backend unavailable: {exc.code.value}"]
            return [], meta
        except Exception:
            meta["warnings"] = ["semantic backend unavailable: INTERNAL"]
            return [], meta
        if not hits:
            meta.update(
                {
                    "retrieval_backend": "hybrid",
                    "semantic_used": True,
                    "index_generation": vector.generation_id or None,
                }
            )
            return [], meta
        filtered_hits: list[VectorHit] = []
        seen_revisions: set[str] = set()
        for hit in hits:
            if hit.revision_id in seen_revisions:
                continue
            seen_revisions.add(hit.revision_id)
            if float(hit.score) < float(self.config.retrieval.semantic_min_score):
                continue
            filtered_hits.append(hit)
        if not filtered_hits:
            meta.update(
                {
                    "retrieval_backend": "hybrid",
                    "semantic_used": True,
                    "index_generation": vector.generation_id or None,
                }
            )
            return [], meta
        revision_ids = [hit.revision_id for hit in filtered_hits]
        id_placeholders = ",".join("?" for _ in revision_ids)
        at_iso = iso(at)
        conn = self.db.connect()
        fresh_readable = set(readable_namespaces(conn, str(session.agent_id), at))
        fresh_namespaces = [namespace for namespace in namespaces if namespace in fresh_readable]
        where_sql, where_params = self._compact_sql_where(
            fresh_namespaces, lifecycles, filters, scope_match, at_iso
        )
        generation = vector.generation_id or ""
        state_join = ""
        state_clause = ""
        state_params: list[Any] = []
        if generation:
            state_join = "JOIN entry_index_state idx ON idx.revision_id = r.revision_id"
            state_clause = " AND idx.generation_id = ? AND idx.content_hash = r.content_hash"
            state_params = [generation]
        rows = conn.execute(
            f"""
            SELECT {self._compact_select()}, NULL AS rank
            {self._compact_from()}
            {state_join}
            WHERE r.revision_id IN ({id_placeholders}) AND {where_sql}{state_clause}
            """,
            (*revision_ids, *where_params, *state_params),
        ).fetchall()
        row_by_revision = {str(row["revision_id"]): row for row in rows}
        ordered: list[_CompactCandidate] = []
        for hit in filtered_hits:
            row = row_by_revision.get(hit.revision_id)
            if row is None:
                continue
            if str(row["entry_id"]) != hit.entry_id:
                continue
            candidate = _row_compact_candidate(row)
            matched = self._candidate_eligible(
                candidate, filters, scope_match, fresh_readable, lifecycles, at
            )
            if matched is None:
                continue
            candidate.match = matched
            candidate.channels.add("semantic")
            ordered.append(candidate)
        reranked = False
        reranker = self.integrations.reranker
        if reranker.available and ordered:
            top_n = min(len(ordered), max(1, int(self.config.integrations.reranker.top_n)))
            head = ordered[:top_n]
            tail = ordered[top_n:]
            rerank_candidates = [
                RerankCandidate(
                    entry_id=candidate.entry_id,
                    revision_id=candidate.revision_id,
                    title=candidate.title,
                    claim=candidate.claim,
                    scope=candidate.scope.model_dump(exclude_none=True),
                    evidence_class=candidate.evidence_class.value,
                    tags=tuple(candidate.tags),
                )
                for candidate in head
            ]
            try:
                order = reranker.rerank(query, rerank_candidates, top_n)
            except Exception:
                order = [candidate.entry_id for candidate in head]
                meta["warnings"] = [*meta["warnings"], "reranker unavailable; lexical order kept"]
            allowed_ids = {candidate.entry_id for candidate in head}
            by_entry = {candidate.entry_id: candidate for candidate in head}
            reordered: list[_CompactCandidate] = []
            seen_entries: set[str] = set()
            for entry_id in order:
                if entry_id in allowed_ids and entry_id in by_entry and entry_id not in seen_entries:
                    reordered.append(by_entry[entry_id])
                    seen_entries.add(entry_id)
            for candidate in head:
                if candidate.entry_id not in seen_entries:
                    reordered.append(candidate)
                    seen_entries.add(candidate.entry_id)
            ordered = reordered + tail
            reranked = True
        meta.update(
            {
                "retrieval_backend": "hybrid",
                "semantic_used": True,
                "reranked": reranked,
                "index_generation": generation or None,
            }
        )
        return ordered, meta

    def _compact_conflict_maps(
        self,
        conn: sqlite3.Connection,
        candidates: Sequence[_CompactCandidate],
        readable: set[str],
    ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        contradictions: dict[str, list[str]] = {}
        pending_by_entry: dict[str, list[str]] = {}
        revisions = [candidate.revision_id for candidate in candidates]
        if not revisions:
            return contradictions, pending_by_entry
        placeholders = ",".join("?" for _ in revisions)
        edges = conn.execute(
            f"""
            SELECT from_revision_id, to_revision_id FROM provenance_edges
            WHERE relation = 'contradicts'
              AND (from_revision_id IN ({placeholders}) OR to_revision_id IN ({placeholders}))
            """,
            (*revisions, *revisions),
        ).fetchall()
        other_ids: list[str] = []
        for row in edges:
            left = str(row["from_revision_id"])
            right = str(row["to_revision_id"])
            if left != right:
                if right not in other_ids:
                    other_ids.append(right)
                if left not in other_ids:
                    other_ids.append(left)
        other_readable: dict[str, bool] = {}
        if other_ids:
            other_placeholders = ",".join("?" for _ in other_ids)
            other_rows = conn.execute(
                f"""
                SELECT r.revision_id, e.namespace
                FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id
                WHERE r.revision_id IN ({other_placeholders})
                """,
                tuple(other_ids),
            ).fetchall()
            for row in other_rows:
                other_readable[str(row["revision_id"])] = str(row["namespace"]) in readable
        in_scope = set(revisions)
        for row in edges:
            left = str(row["from_revision_id"])
            right = str(row["to_revision_id"])
            if left == right:
                continue
            if left in in_scope and other_readable.get(right, False):
                contradictions.setdefault(left, [])
                if right not in contradictions[left]:
                    contradictions[left].append(right)
            if right in in_scope and other_readable.get(left, False):
                contradictions.setdefault(right, [])
                if left not in contradictions[right]:
                    contradictions[right].append(left)
        entry_ids = sorted({candidate.entry_id for candidate in candidates})
        if entry_ids:
            entry_placeholders = ",".join("?" for _ in entry_ids)
            pending_rows = conn.execute(
                f"""
                SELECT r.revision_id, r.entry_id, e.namespace
                FROM entry_revisions r
                JOIN entries e ON e.entry_id = r.entry_id
                JOIN discovery d ON d.revision_id = r.revision_id
                WHERE r.entry_id IN ({entry_placeholders})
                  AND r.lifecycle = 'candidate'
                  AND d.slot = 'pending'
                ORDER BY r.created_at ASC, r.revision_id ASC
                """,
                tuple(entry_ids),
            ).fetchall()
            for row in pending_rows:
                if str(row["namespace"]) not in readable:
                    continue
                pending_by_entry.setdefault(str(row["entry_id"]), [])
                revision = str(row["revision_id"])
                if revision not in pending_by_entry[str(row["entry_id"])]:
                    pending_by_entry[str(row["entry_id"])].append(revision)
        return contradictions, pending_by_entry

    def _decorate_compact_candidates(
        self,
        conn: sqlite3.Connection,
        candidates: Sequence[_CompactCandidate],
        readable: set[str],
        at: datetime,
    ) -> None:
        contradictions, pending_by_entry = self._compact_conflict_maps(conn, candidates, readable)
        for candidate in candidates:
            warnings = list(candidate.warnings)
            related_contradictions = contradictions.get(candidate.revision_id, [])
            if related_contradictions:
                candidate.disputed = True
                warnings.extend(f"conflict: contradicts revision {other}" for other in related_contradictions)
            if candidate.lifecycle is Lifecycle.DISPUTED:
                warnings.append("disputed: conflicting evidence exists")
            related_pending = [
                other
                for other in pending_by_entry.get(candidate.entry_id, [])
                if other != candidate.revision_id
            ]
            if candidate.lifecycle in {Lifecycle.PUBLISHED, Lifecycle.DISPUTED} and related_pending:
                candidate.pending_correction = True
                warnings.extend(
                    f"pending correction: revision {other} (candidate) under review"
                    for other in related_pending[:3]
                )
            if candidate.lifecycle is Lifecycle.CANDIDATE:
                warnings.append("candidate: not yet reviewed")
                if candidate.evidence_class is EvidenceClass.UNVERIFIED:
                    warnings.append("unverified")
                if candidate.slot == "pending":
                    candidate.pending_correction = True
                    warnings.append("pending correction candidate: awaiting review")
                if candidate.importance > 3:
                    warnings.append("importance proposal awaits review")
            if (
                candidate.evidence_class is EvidenceClass.UNVERIFIED
                and candidate.lifecycle is not Lifecycle.CANDIDATE
            ):
                warnings.append("unverified")
            if candidate.review_after is not None and candidate.review_after <= at:
                warnings.append("review_after date passed; revalidate")
            if candidate.match is not None and candidate.match.qualified:
                missing = candidate.match.missing_dimensions
                if missing:
                    warnings.append("qualified scope (missing: " + ",".join(missing) + ")")
                else:
                    warnings.append("qualified scope")
            candidate.warnings = list(dict.fromkeys(warnings))

    @staticmethod
    def _evidence_basis(candidate: _CompactCandidate, corroboration_roots: int) -> float:
        kind = candidate.kind
        evidence_class = candidate.evidence_class
        if (
            kind in {Kind.PREFERENCE, Kind.INSTRUCTION, Kind.DECISION}
            and evidence_class is EvidenceClass.OPERATOR_CONFIRMED
        ):
            return 1.0
        if evidence_class is EvidenceClass.REPRODUCED:
            return 0.95 if corroboration_roots >= 2 else 0.90
        if evidence_class is EvidenceClass.SOURCE_CHECKED:
            return 0.70
        if evidence_class is EvidenceClass.OPERATOR_CONFIRMED:
            # Operator confirmation does not upgrade an unchecked technical
            # claim; bound evidence supports the observation level only.
            if kind is Kind.OBSERVATION and candidate.evidence_count > 0:
                return 0.45
            return 0.25
        if kind is Kind.HYPOTHESIS:
            return 0.10
        if kind is Kind.OBSERVATION and candidate.evidence_count > 0:
            return 0.45
        return 0.25

    def _freshness(self, candidate: _CompactCandidate, at: datetime) -> float:
        if candidate.kind in {Kind.PREFERENCE, Kind.INSTRUCTION}:
            return 1.0
        base = candidate.last_verified_at or candidate.created_at or at
        if base.tzinfo is None:
            base = base.replace(tzinfo=UTC)
        age_days = max(0.0, (at - base.astimezone(UTC)).total_seconds() / 86400.0)
        text = " ".join(
            (
                candidate.title,
                candidate.claim,
                candidate.conditions or "",
                " ".join(candidate.tags),
            )
        ).casefold()
        half_lives = self.config.retrieval.half_life_days
        if any(marker in text for marker in ("availability", "uptime", "service down", "service up")):
            half_life = int(half_lives.get("service", 2))
        elif any(
            marker in text
            for marker in (
                "benchmark",
                "performance",
                "throughput",
                "latency",
                "speedup",
                "bandwidth",
                "flops",
            )
        ):
            half_life = int(half_lives.get("performance", 45))
        elif any(
            marker in text for marker in ("compiler", "workaround", "gcc", "clang", "nvcc", "ptxas", "msvc")
        ):
            half_life = int(half_lives.get("compiler", 90))
        else:
            half_life = int(half_lives.get("host", 30))
        half_life = max(1, half_life)
        return float(2.0 ** (-age_days / float(half_life)))

    @staticmethod
    def _utility_scores(conn: sqlite3.Connection, revision_ids: Sequence[str]) -> dict[str, float]:
        if not revision_ids:
            return {}
        placeholders = ",".join("?" for _ in revision_ids)
        rows = conn.execute(
            f"""
            SELECT revision_id, root_id, category, created_at, feedback_id
            FROM feedback
            WHERE revision_id IN ({placeholders})
            ORDER BY created_at ASC, feedback_id ASC
            """,
            tuple(revision_ids),
        ).fetchall()
        deduped: dict[tuple[str, str], str] = {}
        for row in rows:
            key = (str(row["revision_id"]), str(row["root_id"]))
            if key not in deduped:
                deduped[key] = str(row["category"])
        counts: dict[str, list[int]] = {}
        for (revision_id, _root), category in deduped.items():
            entry = counts.setdefault(revision_id, [0, 0])
            if category in {"helpful", "essential"}:
                entry[0] += 1
            entry[1] += 1
        result: dict[str, float] = {}
        for revision_id in revision_ids:
            helpful, total = counts.get(revision_id, [0, 0])
            result[revision_id] = (helpful + 2.0) / (total + 4.0)
        return result

    @staticmethod
    def _corroboration_roots(conn: sqlite3.Connection, revision_ids: Sequence[str]) -> dict[str, int]:
        if not revision_ids:
            return {}
        placeholders = ",".join("?" for _ in revision_ids)
        rows = conn.execute(
            f"""
            SELECT revision_id, COUNT(DISTINCT author_root_id) AS roots
            FROM revision_corroborations
            WHERE revision_id IN ({placeholders})
            GROUP BY revision_id
            """,
            tuple(revision_ids),
        ).fetchall()
        return {str(row["revision_id"]): int(row["roots"]) for row in rows}

    def _topic_revision_ids(
        self, conn: sqlite3.Connection, topic_ids: Sequence[str], readable: set[str]
    ) -> set[str]:
        if not topic_ids:
            return set()
        placeholders = ",".join("?" for _ in topic_ids)
        rows = conn.execute(
            f"""
            SELECT DISTINCT rt.revision_id, t.namespace
            FROM revision_topics rt
            JOIN topics t ON t.topic_id = rt.topic_id
            WHERE rt.topic_id IN ({placeholders})
            """,
            tuple(topic_ids),
        ).fetchall()
        return {str(row["revision_id"]) for row in rows if str(row["namespace"]) in readable}

    def _revalidate_semantic_candidates(
        self,
        conn: sqlite3.Connection,
        semantic: Sequence[_CompactCandidate],
        *,
        namespaces: Sequence[str],
        filters: SearchFilters,
        scope_match: ScopeMatch,
        readable: set[str],
        lifecycles: set[Lifecycle],
        at: datetime,
    ) -> list[_CompactCandidate]:
        """Re-hydrate semantic hits from canonical rows inside a read snapshot."""
        if not semantic or not namespaces:
            return []
        ordered_ids = list(dict.fromkeys(candidate.revision_id for candidate in semantic))
        original_by_id = {candidate.revision_id: candidate for candidate in semantic}
        placeholders = ",".join("?" for _ in ordered_ids)
        where_sql, where_params = self._compact_sql_where(
            namespaces, lifecycles, filters, scope_match, iso(at)
        )
        rows = conn.execute(
            f"""
            SELECT {self._compact_select()}, NULL AS rank
            {self._compact_from()}
            WHERE r.revision_id IN ({placeholders}) AND {where_sql}
            """,
            (*ordered_ids, *where_params),
        ).fetchall()
        row_by_revision = {str(row["revision_id"]): row for row in rows}
        revalidated: list[_CompactCandidate] = []
        for revision_id in ordered_ids:
            row = row_by_revision.get(revision_id)
            if row is None:
                continue
            original = original_by_id[revision_id]
            if str(row["entry_id"]) != original.entry_id:
                continue
            candidate = _row_compact_candidate(row)
            matched = self._candidate_eligible(
                candidate,
                filters,
                scope_match,
                readable,
                lifecycles,
                at,
            )
            if matched is None:
                continue
            candidate.match = matched
            candidate.channels.add("semantic")
            revalidated.append(candidate)
        return revalidated

    def _rank_compact_candidates(
        self,
        conn: sqlite3.Connection,
        lexical: Mapping[str, _CompactCandidate],
        semantic: Sequence[_CompactCandidate],
        *,
        filters: SearchFilters,
        scope_match: ScopeMatch,
        readable: set[str],
        lifecycles: set[Lifecycle],
        at: datetime,
        query: str,
        lexical_meta: Mapping[str, Any],
        semantic_meta: Mapping[str, Any],
        topic_ids: Sequence[str] = (),
    ) -> tuple[list[_CompactCandidate], dict[str, Any]]:
        merged: dict[str, _CompactCandidate] = {}
        for revision_id, candidate in lexical.items():
            merged[revision_id] = candidate
        for candidate in semantic:
            existing = merged.get(candidate.revision_id)
            if existing is None:
                merged[candidate.revision_id] = candidate
            else:
                existing.channels |= candidate.channels
                if existing.match is None:
                    existing.match = candidate.match
        eligible: list[_CompactCandidate] = []
        for candidate in merged.values():
            matched = self._candidate_eligible(candidate, filters, scope_match, readable, lifecycles, at)
            if matched is None:
                continue
            candidate.match = matched
            eligible.append(candidate)
        if topic_ids:
            allowed_topic_revisions = self._topic_revision_ids(conn, topic_ids, readable)
            eligible = [
                candidate for candidate in eligible if candidate.revision_id in allowed_topic_revisions
            ]
        if not eligible:
            return [], {
                "retrieval_backend": "fts5",
                "semantic_used": bool(semantic_meta.get("semantic_used", False)),
                "reranked": bool(semantic_meta.get("reranked", False)),
                "index_generation": semantic_meta.get("index_generation"),
                "warnings": [
                    *list(lexical_meta.get("warnings", [])),
                    *list(semantic_meta.get("warnings", [])),
                ],
                "incomplete": bool(lexical_meta.get("incomplete", False)),
                "incomplete_reason": lexical_meta.get("incomplete_reason"),
            }
        self._decorate_compact_candidates(conn, eligible, readable, at)

        phrase = _extract_phrase(query, filters.exact_phrase)
        distinctive = set(lexical_meta.get("distinctive_identifiers", ()))
        meaningful = tuple(lexical_meta.get("meaningful_tokens", ()))
        for candidate in eligible:
            text = _identifier_text(candidate.title, candidate.claim, candidate.conditions)
            candidate.exact_identifier = _exact_identifier(candidate, distinctive)
            candidate.exact_phrase = bool(phrase and phrase.casefold() in text.casefold())
            candidate_ids = _identifier_tokens(_identifier_haystack(candidate))
            candidate.distinctive_matches = len(distinctive & candidate_ids)
            words = {token.casefold() for token in tokenize(text)}
            if meaningful:
                candidate.match_coverage = sum(1 for token in meaningful if token in words) / len(meaningful)
            else:
                candidate.match_coverage = 0.0
            candidate.latest_verified = (
                candidate.last_verified_at or candidate.created_at or candidate.observed_at
            )

        def lexical_key(candidate: _CompactCandidate) -> tuple[Any, ...]:
            return (
                candidate.bm25 if candidate.bm25 is not None else float("inf"),
                -(candidate.created_at.timestamp() if candidate.created_at is not None else 0.0),
                candidate.revision_id,
            )

        lanes: dict[str, list[_CompactCandidate]] = {}
        if distinctive:
            exact_lane = [candidate for candidate in eligible if candidate.exact_identifier]
            if exact_lane:
                lanes["exact_identifier"] = sorted(exact_lane, key=lexical_key)
            distinctive_lane = [candidate for candidate in eligible if candidate.distinctive_matches > 0]
            if distinctive_lane:
                distinctive_lane.sort(
                    key=lambda candidate: (
                        -candidate.distinctive_matches,
                        *lexical_key(candidate),
                    )
                )
                lanes["distinctive"] = distinctive_lane
        if phrase is not None:
            phrase_lane = [candidate for candidate in eligible if candidate.exact_phrase]
            if phrase_lane:
                lanes["phrase"] = sorted(phrase_lane, key=lexical_key)
        if meaningful:
            coverage_min = float(getattr(self.config.retrieval, "match_coverage_min", 0.5))
            coverage_lane = [candidate for candidate in eligible if candidate.match_coverage >= coverage_min]
            if coverage_lane:
                coverage_lane.sort(
                    key=lambda candidate: (
                        -candidate.match_coverage,
                        *lexical_key(candidate),
                    )
                )
                lanes["coverage"] = coverage_lane
        lexical_lane = [
            candidate for candidate in eligible if candidate.channels & {"lexical", "identifier", "alias"}
        ]
        if lexical_lane:
            lanes["lexical"] = sorted(lexical_lane, key=lexical_key)
        semantic_order = {candidate.revision_id: index for index, candidate in enumerate(semantic)}
        semantic_lane = [candidate for candidate in eligible if candidate.revision_id in semantic_order]
        if semantic_lane:
            semantic_lane.sort(
                key=lambda candidate: semantic_order.get(candidate.revision_id, len(semantic_order))
            )
            lanes["semantic"] = semantic_lane
        lane_ranks: dict[str, dict[str, int]] = {
            name: {candidate.revision_id: index for index, candidate in enumerate(rows)}
            for name, rows in lanes.items()
        }
        active_channels = len(lane_ranks)
        k = int(self.config.retrieval.rrf_k)
        best_possible = (active_channels / float(k + 1)) if active_channels else 0.0
        revision_ids = [candidate.revision_id for candidate in eligible]
        if len(eligible) > 1:
            utility = self._utility_scores(conn, revision_ids)
            corroboration = self._corroboration_roots(conn, revision_ids)
        else:
            utility = {}
            corroboration = {}
        weights = {name: self._weight(name) for name in ("R", "A", "E", "I", "F", "U")}
        for candidate in eligible:
            rrf_sum = 0.0
            for rank_map in lane_ranks.values():
                rank_index = rank_map.get(candidate.revision_id)
                if rank_index is not None:
                    rrf_sum += 1.0 / (k + rank_index + 1)
            relevance = rrf_sum / best_possible if best_possible > 0 else 0.0
            applicability = candidate.match.applicability if candidate.match is not None else 0.0
            importance = candidate.importance
            if candidate.lifecycle is Lifecycle.CANDIDATE and importance > 3:
                importance = 3
            normalized_importance = (importance - 1) / 4.0
            evidence = self._evidence_basis(candidate, corroboration.get(candidate.revision_id, 0))
            freshness = self._freshness(candidate, at)
            utility_value = utility.get(candidate.revision_id, 0.5)
            score = (
                weights["R"] * relevance
                + weights["A"] * applicability
                + weights["E"] * evidence
                + weights["I"] * normalized_importance
                + weights["F"] * freshness
                + weights["U"] * utility_value
            )
            candidate.score = score

        def sort_key(candidate: _CompactCandidate) -> tuple[Any, ...]:
            latest = candidate.latest_verified
            latest_ts = latest.timestamp() if latest is not None else 0.0
            return (
                -candidate.score,
                0 if candidate.exact_identifier else 1,
                -latest_ts,
                candidate.revision_id,
            )

        eligible.sort(key=sort_key)
        deduped: list[_CompactCandidate] = []
        seen: dict[str, _CompactCandidate] = {}
        for candidate in eligible:
            conflict_like = candidate.disputed or candidate.pending_correction
            key = "|".join(
                (
                    candidate.namespace,
                    candidate.semantic_hash or candidate.content_hash,
                    " ".join(candidate.claim.split()).casefold(),
                    json.dumps(candidate.scope.model_dump(exclude_none=True), sort_keys=True),
                    " ".join((candidate.conditions or "").split()).casefold(),
                    " ".join((candidate.expected_result or "").split()).casefold(),
                    " ".join((candidate.limitations or "").split()).casefold(),
                    candidate.valid_from.isoformat() if candidate.valid_from is not None else "",
                    candidate.valid_until.isoformat() if candidate.valid_until is not None else "",
                )
            )
            if (
                key in seen
                and not conflict_like
                and not seen[key].disputed
                and not seen[key].pending_correction
            ):
                primary = seen[key]
                candidate.duplicate_of = primary.entry_id
                primary.warnings = list(
                    dict.fromkeys(
                        (
                            *primary.warnings,
                            f"duplicate of entry {primary.entry_id}",
                        )
                    )
                )
                continue
            seen[key] = candidate
            deduped.append(candidate)
        meta = {
            "retrieval_backend": (
                "hybrid" if semantic_meta.get("semantic_used") and "semantic" in lane_ranks else "fts5"
            ),
            "semantic_used": bool(semantic_meta.get("semantic_used", False)),
            "reranked": bool(semantic_meta.get("reranked", False)),
            "index_generation": semantic_meta.get("index_generation"),
            "warnings": [
                *list(lexical_meta.get("warnings", [])),
                *list(semantic_meta.get("warnings", [])),
            ],
            "incomplete": bool(lexical_meta.get("incomplete", False)),
            "incomplete_reason": lexical_meta.get("incomplete_reason"),
        }
        return deduped, meta

    def _compact_variants(self, candidate: _CompactCandidate) -> list[tuple[CompactResult, bool]]:
        warnings = tuple(dict.fromkeys(candidate.warnings))
        full = CompactResult(
            entry_id=candidate.entry_id,
            revision_id=candidate.revision_id,
            kind=candidate.kind,
            lifecycle=candidate.lifecycle,
            evidence_class=candidate.evidence_class,
            claim=candidate.claim,
            scope=candidate.scope,
            title=candidate.title,
            conditions=candidate.conditions,
            limitations=candidate.limitations,
            warnings=warnings,
            duplicate_of=candidate.duplicate_of,
            disputed=candidate.disputed,
            pending_correction=candidate.pending_correction,
        )
        variants: list[tuple[CompactResult, bool]] = [(full, False)]
        protected = candidate.disputed or candidate.pending_correction
        for limit in (600, 240):
            shortened = _shorten_claim(candidate.claim, limit=limit, protected=protected)
            if shortened is None or shortened == candidate.claim:
                continue
            if any(existing.claim == shortened for existing, _ in variants):
                continue
            variants.append(
                (
                    full.model_copy(
                        update={
                            "claim": shortened,
                            "warnings": (
                                *full.warnings,
                                "claim shortened for budget; use get_entry for full text",
                            ),
                        }
                    ),
                    True,
                )
            )
        deferred = full.model_copy(
            update={
                "claim": "Details deferred for budget; use get_entry with entry_id and revision_id.",
                "title": None,
                "conditions": None,
                "limitations": None,
                "warnings": (
                    *full.warnings,
                    "result details deferred for budget; use get_entry with entry_id and revision_id",
                ),
            }
        )
        if all(existing.claim != deferred.claim for existing, _ in variants):
            variants.append((deferred, True))
        return variants

    def _pack_compact_page(
        self,
        variants_list: Sequence[Sequence[tuple[CompactResult, bool]]],
        revision_ids: Sequence[str],
        conflict_flags: Sequence[bool],
        make_response: Callable[
            [tuple[CompactResult, ...], str | None, tuple[str, ...], bool, str | None],
            BaseModel,
        ],
        *,
        max_results: int,
        max_bytes: int,
        initial_warnings: Sequence[str] = (),
        initial_incomplete: bool = False,
        initial_reason: str | None = None,
        allow_cursor: bool = True,
    ) -> tuple[tuple[CompactResult, ...], tuple[str, ...], tuple[str, ...], bool, str | None]:
        base_warnings = list(initial_warnings)
        cursor_placeholder = _CURSOR_PLACEHOLDER if allow_cursor else None
        # Each selection is (item index, variant index); items stay in rank order.
        selected: list[tuple[int, int]] = []
        skipped = 0
        conflict_omitted = False

        def build_warnings() -> list[str]:
            warnings = list(base_warnings)
            if skipped > 0:
                warnings.append(f"{skipped} result(s) omitted for budget")
            if conflict_omitted:
                warnings.append("conflict or pending correction result omitted for budget; use get_entry")
            return warnings

        def incomplete_now() -> tuple[bool, str | None]:
            if initial_incomplete:
                return True, initial_reason
            # Budget deferral is paginated through next_cursor (search_compact)
            # or reported in the context truncation field; only an unpaginable
            # omission is a true incomplete status.
            if not allow_cursor and (skipped > 0 or conflict_omitted):
                return True, "some results could not be serialized within budget"
            return False, None

        def measure(
            selection: Sequence[tuple[int, int]],
            *,
            cursor_possible: bool,
        ) -> bool:
            results = tuple(variants_list[item][variant][0] for item, variant in selection)
            cursor = cursor_placeholder if (allow_cursor and cursor_possible) else None
            warnings = tuple(build_warnings())
            incomplete, reason = incomplete_now()
            model = make_response(results, cursor, warnings, incomplete, reason)
            return envelope_bytes(model.model_dump(mode="json")) <= max_bytes

        index = 0
        while index < len(variants_list):
            if len(selected) >= max_results:
                break
            accepted_variant: int | None = None
            for variant_index in range(len(variants_list[index])):
                trial = [*selected, (index, variant_index)]
                if measure(trial, cursor_possible=len(trial) < len(variants_list)):
                    accepted_variant = variant_index
                    break
            if accepted_variant is not None:
                selected.append((index, accepted_variant))
                index += 1
                continue
            # The new item does not fit even at its smallest variant. Only
            # continue downsizing earlier items that already needed a shorter
            # variant themselves (for example an oversized first result);
            # never cascade-shrink top-ranked full results to admit lower ones.
            added = False
            while True:
                shrink_pos = next(
                    (
                        position
                        for position in range(len(selected) - 1, -1, -1)
                        if selected[position][1] > 0
                        and selected[position][1] + 1 < len(variants_list[selected[position][0]])
                    ),
                    None,
                )
                if shrink_pos is None:
                    break
                item_index, variant_index = selected[shrink_pos]
                selected[shrink_pos] = (item_index, variant_index + 1)
                found_variant: int | None = None
                for candidate_variant in range(len(variants_list[index])):
                    trial = [*selected, (index, candidate_variant)]
                    if measure(trial, cursor_possible=len(trial) < len(variants_list)):
                        found_variant = candidate_variant
                        break
                if found_variant is not None:
                    selected.append((index, found_variant))
                    index += 1
                    added = True
                    break
            if added:
                continue
            skipped += 1
            if conflict_flags[index]:
                conflict_omitted = True
            index += 1

        def deferred_ids() -> list[str]:
            selected_positions = {position for position, _variant in selected}
            return [
                revision_ids[position]
                for position in range(len(revision_ids))
                if position not in selected_positions
            ]

        remaining_ids = deferred_ids()
        while True:
            final_results = tuple(variants_list[item][variant][0] for item, variant in selected)
            final_warnings = tuple(build_warnings())
            if measure(selected, cursor_possible=bool(remaining_ids)):
                incomplete, reason = incomplete_now()
                return final_results, tuple(remaining_ids), final_warnings, incomplete, reason
            if selected:
                selected.pop()
                remaining_ids = deferred_ids()
                continue
            # No results selected: shed optional warnings to reach the floor.
            if conflict_omitted:
                conflict_omitted = False
                continue
            if skipped > 0:
                skipped = 0
                continue
            if base_warnings:
                base_warnings = base_warnings[:-1]
                continue
            # The floor was validated before searching; this is defensive.
            incomplete, reason = incomplete_now()
            return final_results, tuple(remaining_ids), final_warnings, incomplete, reason

    # -- snapshots and watermarks ---------------------------------------
    def _compact_query_hash(
        self,
        query: str,
        filters: SearchFilters,
        scope_match: ScopeMatch,
        namespaces: Sequence[str],
        topic_ids: Sequence[str] = (),
    ) -> str:
        payload = {
            "query": query,
            "filters": filters.model_dump(mode="json"),
            "mode": scope_match.value,
            "namespaces": sorted(namespaces),
            "topic_ids": sorted(topic_ids),
        }
        return hashlib.sha256(_compact_json(payload).encode("utf-8")).hexdigest()

    @staticmethod
    def _snapshot_restart() -> ServiceError:
        return ServiceError(
            ErrorCode.CURSOR_RESTART,
            "search cursor expired or revoked; restart the query",
            details={"restart": True},
        )

    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row) -> _PageSnapshot:
        filters = SearchFilters.model_validate(json.loads(str(row["filters_json"])))
        lifecycles = frozenset(
            Lifecycle(str(lifecycle)) for lifecycle in json.loads(str(row["lifecycles_json"]))
        )
        return _PageSnapshot(
            handle=str(row["handle_id"]),
            agent_id=str(row["agent_id"]),
            session_id=str(row["session_id"]),
            query_hash=str(row["query_hash"]),
            revision_ids=tuple(str(item) for item in json.loads(str(row["revision_ids"]))),
            created_at=parse_iso(str(row["created_at"])).timestamp(),
            expires_at=parse_iso(str(row["expires_at"])).timestamp(),
            db_epoch=str(row["db_epoch"]),
            grant_generation=str(row["grant_generation"]),
            filters=filters,
            scope_scope=filters.scope,
            scope_match=ScopeMatch(str(row["scope_match"])),
            lifecycles=lifecycles,
            namespaces=tuple(str(item) for item in json.loads(str(row["namespaces_json"]))),
            query=str(row["query_text"]),
            topic_ids=tuple(str(item) for item in json.loads(str(row["topic_ids_json"]))),
        )

    def _store_snapshot(
        self,
        session: SessionInfo,
        *,
        query_hash: str,
        revision_ids: Sequence[str],
        filters: SearchFilters,
        scope_match: ScopeMatch,
        lifecycles: set[Lifecycle],
        namespaces: Sequence[str],
        query: str,
        at: datetime,
        topic_ids: Sequence[str] = (),
        db_epoch: str | None = None,
        grant_generation: str | None = None,
    ) -> str:
        token = "cs_" + secrets.token_urlsafe(24)
        ttl_s = float(self.config.retrieval.page_cursor_ttl_s)
        expires_at = at + timedelta(seconds=max(1.0, ttl_s))
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM page_snapshots WHERE expires_at <= ?", (iso(at),))
            limit = int(self.config.retrieval.page_cursor_max)
            existing = conn.execute(
                "SELECT handle_id FROM page_snapshots ORDER BY created_at ASC, handle_id ASC"
            ).fetchall()
            excess = len(existing) - limit + 1
            if excess > 0:
                for row in existing[:excess]:
                    conn.execute(
                        "DELETE FROM page_snapshots WHERE handle_id = ?",
                        (str(row["handle_id"]),),
                    )
            epoch = db_epoch if db_epoch is not None else database_epoch(conn)
            grant = (
                grant_generation
                if grant_generation is not None
                else _grant_generation(conn, str(session.agent_id), at)
            )
            conn.execute(
                """
                INSERT INTO page_snapshots
                    (handle_id, agent_id, session_id, query_hash, revision_ids, offset,
                     created_at, expires_at, db_epoch, grant_generation, filters_json,
                     scope_match, lifecycles_json, namespaces_json, query_text, topic_ids_json)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    token,
                    str(session.agent_id),
                    str(session.session_id),
                    query_hash,
                    json.dumps(list(revision_ids), separators=(",", ":")),
                    iso(at),
                    iso(expires_at),
                    epoch,
                    grant,
                    _compact_json(filters.model_dump(mode="json")),
                    scope_match.value,
                    json.dumps(sorted(lifecycle.value for lifecycle in lifecycles), separators=(",", ":")),
                    json.dumps(list(namespaces), separators=(",", ":")),
                    query,
                    json.dumps(list(topic_ids), separators=(",", ":")),
                ),
            )
        return token

    def _consume_snapshot(
        self,
        session: SessionInfo,
        token: str,
        *,
        query_hash: str,
        namespaces: Sequence[str],
        at: datetime,
    ) -> _PageSnapshot:
        restart = self._snapshot_restart
        stale = False
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM page_snapshots WHERE handle_id = ?", (token,)).fetchone()
            if row is None:
                raise restart()
            snapshot = self._snapshot_from_row(row)
            if snapshot.expires_at <= at.timestamp():
                stale = True
            elif (
                snapshot.agent_id != str(session.agent_id)
                or snapshot.session_id != str(session.session_id)
                or snapshot.query_hash != query_hash
                or set(snapshot.namespaces) != set(namespaces)
            ):
                raise restart()
            elif snapshot.db_epoch != database_epoch(conn) or snapshot.grant_generation != _grant_generation(
                conn, str(session.agent_id), at
            ):
                stale = True
            else:
                readable = readable_namespaces(conn, str(session.agent_id), at)
                stale = any(namespace not in readable for namespace in snapshot.namespaces)
            # Delete in the transaction so the cleanup commits; raising inside
            # the transaction would roll the delete back on stale snapshots.
            conn.execute("DELETE FROM page_snapshots WHERE handle_id = ?", (token,))
        if stale:
            raise restart()
        return snapshot

    def _verify_snapshot_in_snapshot(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        snapshot: _PageSnapshot,
        at: datetime,
    ) -> None:
        restart = self._snapshot_restart
        if snapshot.expires_at <= at.timestamp():
            raise restart()
        if snapshot.agent_id != str(session.agent_id) or snapshot.session_id != str(session.session_id):
            raise restart()
        if snapshot.db_epoch != database_epoch(conn):
            raise restart()
        if snapshot.grant_generation != _grant_generation(conn, str(session.agent_id), at):
            raise restart()
        readable = readable_namespaces(conn, str(session.agent_id), at)
        if any(namespace not in readable for namespace in snapshot.namespaces):
            raise restart()
        try:
            current_namespaces = self._compact_namespaces_for(conn, session, snapshot.filters.namespace, at)
        except ServiceError as exc:
            if exc.code is ErrorCode.FORBIDDEN:
                raise restart() from exc
            raise
        if set(current_namespaces) != set(snapshot.namespaces):
            raise restart()

    def _mint_watermark(
        self,
        session: SessionInfo,
        namespaces: Sequence[str],
        filter_spec: Mapping[str, Any],
        last_seq: int,
        epoch: str,
        at: datetime,
    ) -> str:
        token = "wm_" + secrets.token_urlsafe(24)
        cursor_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        filter_json = json.dumps(
            {
                "namespaces": sorted(str(namespace) for namespace in namespaces),
                "filter": dict(filter_spec),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        ttl_seconds = int(getattr(self.config.limits, "watermark_ttl_s", 30 * 86400))
        with self.db.transaction() as conn:
            if database_epoch(conn) != epoch:
                raise ServiceError(
                    ErrorCode.STALE_SNAPSHOT,
                    "database changed while reading context; retry",
                    details={"restart": True},
                )
            conn.execute("DELETE FROM change_cursors WHERE expires_at <= ?", (iso(at),))
            conn.execute(
                """
                INSERT INTO change_cursors
                    (cursor_hash, agent_id, root_id, session_id, filter_json, grant_generation,
                     db_epoch, last_seq, created_at, expires_at, revoked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    cursor_hash,
                    str(session.agent_id),
                    str(session.root_agent_id),
                    str(session.session_id),
                    filter_json,
                    _grant_generation(conn, str(session.agent_id), at),
                    epoch,
                    int(last_seq),
                    iso(at),
                    iso(at + timedelta(seconds=max(1, ttl_seconds))),
                ),
            )
        return token

    def _snapshot_candidates(
        self,
        conn: sqlite3.Connection,
        snapshot: _PageSnapshot,
        readable: set[str],
        at: datetime,
    ) -> list[_CompactCandidate]:
        at_iso = iso(at)
        if not snapshot.revision_ids:
            return []
        where_sql, where_params = self._compact_sql_where(
            snapshot.namespaces,
            snapshot.lifecycles,
            snapshot.filters,
            snapshot.scope_match,
            at_iso,
        )
        placeholders = ",".join("?" for _ in snapshot.revision_ids)
        rows = conn.execute(
            f"""
            SELECT {self._compact_select()}, NULL AS rank
            {self._compact_from()}
            WHERE r.revision_id IN ({placeholders}) AND {where_sql}
            """,
            (*snapshot.revision_ids, *where_params),
        ).fetchall()
        by_revision = {str(row["revision_id"]): row for row in rows}
        hydrated: list[_CompactCandidate] = []
        for revision_id in snapshot.revision_ids:
            row = by_revision.get(str(revision_id))
            if row is None:
                continue
            candidate = _row_compact_candidate(row)
            matched = self._candidate_eligible(
                candidate,
                snapshot.filters,
                snapshot.scope_match,
                readable,
                set(snapshot.lifecycles),
                at,
            )
            if matched is None:
                continue
            candidate.match = matched
            hydrated.append(candidate)
        self._decorate_compact_candidates(conn, hydrated, readable, at)
        return hydrated

    # -- compact public APIs --------------------------------------------
    def hydrate_compact_results(
        self,
        conn: sqlite3.Connection,
        session: SessionInfo,
        revision_ids: Sequence[str],
        at: datetime,
    ) -> dict[str, CompactResult]:
        return hydrate_compact_results(conn, session, revision_ids, at)

    def search_compact(self, session: SessionInfo, request: SearchCompactRequest) -> CompactSearchResponse:
        at = self._now()
        scope_match = ScopeMatch(request.mode)
        filters = request.filters
        conn = self.db.connect()
        initial_readable_map = readable_namespaces(conn, session.agent_id, at)
        initial_namespaces = self._compact_namespaces_from_readable(
            conn, initial_readable_map, filters.namespace
        )
        initial_readable = set(initial_readable_map)
        include_candidates = (
            self.config.retrieval.include_candidates
            if filters.include_candidates is None
            else bool(filters.include_candidates)
        )
        lifecycles = self._compact_allowed_lifecycles(filters, include_candidates=include_candidates)
        max_results = min(
            request.max_results or int(self.config.retrieval.compact_max_results),
            int(self.config.retrieval.max_results),
        )
        max_bytes = min(
            request.max_bytes or int(self.config.retrieval.compact_search_bytes),
            int(self.config.retrieval.max_bytes),
        )
        floor_model = settle_response(
            CompactSearchResponse(
                results=(),
                next_cursor=_CURSOR_PLACEHOLDER,
                retrieval_backend="fts5",
            )
        )[0]
        min_bytes = envelope_bytes(floor_model.model_dump(mode="json"))
        if max_bytes < min_bytes:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                f"max_bytes must be at least {min_bytes} for a compact search response",
                details={"min_bytes": min_bytes},
            )

        if request.cursor is not None:
            query_hash = self._compact_query_hash(request.query, filters, scope_match, initial_namespaces)
            snapshot = self._consume_snapshot(
                session,
                request.cursor,
                query_hash=query_hash,
                namespaces=initial_namespaces,
                at=at,
            )
            with self.db.read_transaction() as read_conn:
                self._verify_snapshot_in_snapshot(read_conn, session, snapshot, at)
                fresh_readable = set(readable_namespaces(read_conn, session.agent_id, at))
                candidates = self._snapshot_candidates(read_conn, snapshot, fresh_readable, at)
                meta: dict[str, Any] = {
                    "retrieval_backend": "fts5",
                    "semantic_used": False,
                    "reranked": False,
                    "index_generation": None,
                    "warnings": [],
                    "incomplete": False,
                    "incomplete_reason": None,
                }

                def make_cursor_response(
                    results: tuple[CompactResult, ...],
                    next_cursor: str | None,
                    warnings: tuple[str, ...],
                    incomplete: bool,
                    reason: str | None,
                ) -> BaseModel:
                    return settle_response(
                        CompactSearchResponse(
                            results=results,
                            next_cursor=next_cursor,
                            incomplete=incomplete,
                            incomplete_reason=reason,
                            retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                            semantic_used=bool(meta.get("semantic_used", False)),
                            reranked=bool(meta.get("reranked", False)),
                            index_generation=meta.get("index_generation"),
                            warnings=warnings,
                        )
                    )[0]

                variants_list = [self._compact_variants(candidate) for candidate in candidates]
                revision_ids = [candidate.revision_id for candidate in candidates]
                conflict_flags = [
                    bool(candidate.disputed or candidate.pending_correction) for candidate in candidates
                ]
                selected, remaining_ids, warnings, incomplete, reason = self._pack_compact_page(
                    variants_list,
                    revision_ids,
                    conflict_flags,
                    make_cursor_response,
                    max_results=max_results,
                    max_bytes=max_bytes,
                    initial_warnings=list(meta.get("warnings", [])),
                    initial_incomplete=bool(meta.get("incomplete", False)),
                    initial_reason=meta.get("incomplete_reason"),
                    allow_cursor=True,
                )
                snap_epoch = database_epoch(read_conn)
                snap_grant = _grant_generation(read_conn, str(session.agent_id), at)
            next_cursor = None
            if remaining_ids:
                next_cursor = self._store_snapshot(
                    session,
                    query_hash=snapshot.query_hash,
                    revision_ids=remaining_ids,
                    filters=snapshot.filters,
                    scope_match=snapshot.scope_match,
                    lifecycles=set(snapshot.lifecycles),
                    namespaces=snapshot.namespaces,
                    query=snapshot.query,
                    at=at,
                    topic_ids=snapshot.topic_ids,
                    db_epoch=snap_epoch,
                    grant_generation=snap_grant,
                )
            return settle_response(
                CompactSearchResponse(
                    results=selected,
                    next_cursor=next_cursor,
                    incomplete=incomplete,
                    incomplete_reason=reason,
                    retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                    semantic_used=bool(meta.get("semantic_used", False)),
                    reranked=bool(meta.get("reranked", False)),
                    index_generation=meta.get("index_generation"),
                    warnings=warnings,
                )
            )[0]

        pool_limit = max(
            min(max_results * 4, int(self.config.retrieval.work_ceiling)),
            int(self.config.retrieval.lane_pool_min),
            max_results,
        )
        pool_limit = min(pool_limit, int(self.config.retrieval.work_ceiling))
        semantic, semantic_meta = self._compact_semantic_channel(
            session,
            initial_namespaces,
            request.query,
            filters,
            scope_match,
            lifecycles,
            initial_readable,
            max_results=max_results,
            at=at,
        )
        with self.db.read_transaction() as read_conn:
            fresh_readable_map = readable_namespaces(read_conn, session.agent_id, at)
            fresh_readable = set(fresh_readable_map)
            fresh_namespaces = self._compact_namespaces_from_readable(
                read_conn, fresh_readable_map, filters.namespace
            )
            lexical, lexical_meta = self._gather_lexical_compact(
                read_conn,
                fresh_namespaces,
                request.query,
                filters,
                scope_match,
                lifecycles,
                pool_limit=pool_limit,
                at=at,
            )
            fresh_semantic = self._revalidate_semantic_candidates(
                read_conn,
                semantic,
                namespaces=fresh_namespaces,
                filters=filters,
                scope_match=scope_match,
                readable=fresh_readable,
                lifecycles=lifecycles,
                at=at,
            )
            candidates, meta = self._rank_compact_candidates(
                read_conn,
                lexical,
                fresh_semantic,
                filters=filters,
                scope_match=scope_match,
                readable=fresh_readable,
                lifecycles=lifecycles,
                at=at,
                query=request.query,
                lexical_meta=lexical_meta,
                semantic_meta=semantic_meta,
            )

            def make_response(
                results: tuple[CompactResult, ...],
                next_cursor: str | None,
                warnings: tuple[str, ...],
                incomplete: bool,
                reason: str | None,
            ) -> BaseModel:
                return settle_response(
                    CompactSearchResponse(
                        results=results,
                        next_cursor=next_cursor,
                        incomplete=incomplete,
                        incomplete_reason=reason,
                        retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                        semantic_used=bool(meta.get("semantic_used", False)),
                        reranked=bool(meta.get("reranked", False)),
                        index_generation=meta.get("index_generation"),
                        warnings=warnings,
                    )
                )[0]

            variants_list = [self._compact_variants(candidate) for candidate in candidates]
            revision_ids = [candidate.revision_id for candidate in candidates]
            conflict_flags = [
                bool(candidate.disputed or candidate.pending_correction) for candidate in candidates
            ]
            selected, remaining_ids, warnings, incomplete, reason = self._pack_compact_page(
                variants_list,
                revision_ids,
                conflict_flags,
                make_response,
                max_results=max_results,
                max_bytes=max_bytes,
                initial_warnings=list(meta.get("warnings", [])),
                initial_incomplete=bool(meta.get("incomplete", False)),
                initial_reason=meta.get("incomplete_reason"),
                allow_cursor=True,
            )
            query_hash = self._compact_query_hash(request.query, filters, scope_match, fresh_namespaces)
            snap_epoch = database_epoch(read_conn)
            snap_grant = _grant_generation(read_conn, str(session.agent_id), at)
        next_cursor = None
        if remaining_ids:
            next_cursor = self._store_snapshot(
                session,
                query_hash=query_hash,
                revision_ids=remaining_ids,
                filters=filters,
                scope_match=scope_match,
                lifecycles=lifecycles,
                namespaces=fresh_namespaces,
                query=request.query,
                at=at,
                db_epoch=snap_epoch,
                grant_generation=snap_grant,
            )
        return settle_response(
            CompactSearchResponse(
                results=selected,
                next_cursor=next_cursor,
                incomplete=incomplete,
                incomplete_reason=reason,
                retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                semantic_used=bool(meta.get("semantic_used", False)),
                reranked=bool(meta.get("reranked", False)),
                index_generation=meta.get("index_generation"),
                warnings=warnings,
            )
        )[0]

    def find_related(self, session: SessionInfo, request: FindRelatedRequest) -> FindRelatedResponse:
        at = self._now()
        conn = self.db.connect()
        if namespace_kind(conn, request.namespace) is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "namespace not found")
        require_read(conn, session.agent_id, request.namespace, at)
        readable = set(readable_namespaces(conn, session.agent_id, at))
        filters = SearchFilters(
            namespace=request.namespace,
            scope=request.scope,
            include_candidates=True,
        )
        lifecycles = {Lifecycle.PUBLISHED, Lifecycle.DISPUTED, Lifecycle.CANDIDATE}
        query_tokens = set(_meaningful_tokens(request.claim))
        pool_limit = int(self.config.retrieval.work_ceiling)
        candidates: list[_CompactCandidate] = []
        if query_tokens:
            lexical, _meta = self._gather_lexical_compact(
                conn,
                [request.namespace],
                request.claim,
                filters,
                ScopeMatch.APPLICABLE,
                lifecycles,
                pool_limit=pool_limit,
                at=at,
            )
            for candidate in lexical.values():
                matched = self._candidate_eligible(
                    candidate, filters, ScopeMatch.APPLICABLE, readable, lifecycles, at
                )
                if matched is None:
                    continue
                candidate.match = matched
                candidates.append(candidate)
        # Exact duplicates must be found even when tokenization loses a short claim.
        normalized_claim = " ".join(request.claim.split()).casefold()
        rows = conn.execute(
            f"""
            SELECT {self._compact_select()}, NULL AS rank
            {self._compact_from()}
            WHERE d.namespace = ?
              AND r.lifecycle IN ('published', 'disputed', 'candidate')
              AND (d.valid_from IS NULL OR d.valid_from <= ?)
              AND (d.valid_until IS NULL OR d.valid_until > ?)
              AND lower(trim(r.claim)) = ?
            LIMIT ?
            """,
            (request.namespace, iso(at), iso(at), normalized_claim, pool_limit),
        ).fetchall()
        by_revision = {candidate.revision_id: candidate for candidate in candidates}
        for row in rows:
            candidate = _row_compact_candidate(row)
            if candidate.revision_id in by_revision:
                continue
            matched = self._candidate_eligible(
                candidate, filters, ScopeMatch.APPLICABLE, readable, lifecycles, at
            )
            if matched is None:
                continue
            candidate.match = matched
            candidates.append(candidate)
            by_revision[candidate.revision_id] = candidate
        if request.topics:
            placeholders = ",".join("?" for _ in request.topics)
            topic_rows = conn.execute(
                f"""
                SELECT DISTINCT rt.revision_id
                FROM revision_topics rt
                JOIN topics t ON t.topic_id = rt.topic_id
                WHERE t.namespace = ? AND (t.slug IN ({placeholders}) OR t.topic_id IN ({placeholders}))
                """,
                (request.namespace, *request.topics, *request.topics),
            ).fetchall()
            topic_revision_ids = [str(row["revision_id"]) for row in topic_rows]
            if topic_revision_ids:
                topic_placeholders = ",".join("?" for _ in topic_revision_ids)
                rows = conn.execute(
                    f"""
                    SELECT {self._compact_select()}, NULL AS rank
                    {self._compact_from()}
                    WHERE r.revision_id IN ({topic_placeholders})
                      AND d.namespace = ?
                      AND r.lifecycle IN ('published', 'disputed', 'candidate')
                      AND (d.valid_from IS NULL OR d.valid_from <= ?)
                      AND (d.valid_until IS NULL OR d.valid_until > ?)
                    LIMIT ?
                    """,
                    (*topic_revision_ids, request.namespace, iso(at), iso(at), pool_limit),
                ).fetchall()
                for row in rows:
                    candidate = _row_compact_candidate(row)
                    if candidate.revision_id in by_revision:
                        continue
                    matched = self._candidate_eligible(
                        candidate, filters, ScopeMatch.APPLICABLE, readable, lifecycles, at
                    )
                    if matched is None:
                        continue
                    candidate.match = matched
                    candidates.append(candidate)
                    by_revision[candidate.revision_id] = candidate
        if not candidates:
            return FindRelatedResponse(hints=())
        self._decorate_compact_candidates(conn, candidates, readable, at)
        request_scope_norm = {
            dimension: normalize_dimension(dimension, value)
            for dimension in SCOPE_DIMENSIONS
            if (value := getattr(request.scope, dimension)) is not None and str(value).strip()
        }
        request_negated = bool(
            re.search(r"\b(?:not|no|never|without|cannot|can't)\b", request.claim, re.IGNORECASE)
        )
        contradict_map = self._contradictions_for(
            (c.revision_id for c in candidates),
            readable=readable,
            conn=conn,
        )
        hints: list[tuple[int, float, float, str, RelatedHint]] = []
        for candidate in candidates:
            candidate_scope_norm = {
                dimension: normalize_dimension(dimension, value)
                for dimension in SCOPE_DIMENSIONS
                if (value := getattr(candidate.scope, dimension)) is not None and str(value).strip()
            }
            claim_norm = " ".join(candidate.claim.split()).casefold()
            duplicate = claim_norm == normalized_claim and candidate_scope_norm == request_scope_norm
            candidate_tokens = set(_meaningful_tokens(candidate.claim)) | set(
                _meaningful_tokens(candidate.title)
            )
            overlap = query_tokens & candidate_tokens
            topic_match = bool(request.topics) and candidate.revision_id in {
                str(row["revision_id"])
                for row in conn.execute(
                    "SELECT revision_id FROM revision_topics WHERE revision_id = ?",
                    (candidate.revision_id,),
                ).fetchall()
            }
            if not duplicate and not overlap and not topic_match and not candidate.disputed:
                continue
            candidate_negated = bool(
                re.search(
                    r"\b(?:not|no|never|without|cannot|can't)\b",
                    candidate.claim,
                    re.IGNORECASE,
                )
            )
            conflict = (
                candidate.lifecycle is Lifecycle.DISPUTED
                or bool(contradict_map.get(candidate.revision_id))
                or (bool(overlap) and candidate_negated != request_negated)
            )
            if duplicate:
                kind = "duplicate"
                kind_rank = 0
            elif conflict:
                kind = "conflict"
                kind_rank = 1
            else:
                kind = "possible_overlap"
                kind_rank = 2
            score = float(len(overlap)) / float(max(1, len(query_tokens)))
            warnings = list(candidate.warnings)
            if kind == "duplicate":
                warnings.append("exact duplicate claim and scope; advisory hint only")
            elif kind == "conflict":
                warnings.append("possible conflict; both versions must be inspected")
            if candidate.evidence_class is EvidenceClass.UNVERIFIED:
                warnings.append("unverified candidate")
            hint = RelatedHint(
                kind=kind,
                entry_id=candidate.entry_id,
                revision_id=candidate.revision_id,
                title=candidate.title,
                claim=candidate.claim,
                lifecycle=candidate.lifecycle,
                evidence_class=candidate.evidence_class,
                warnings=tuple(dict.fromkeys(warnings)),
            )
            latest = candidate.last_verified_at or candidate.created_at or candidate.observed_at
            latest_ts = latest.timestamp() if latest is not None else 0.0
            hints.append((kind_rank, -score, -latest_ts, candidate.revision_id, hint))
        hints.sort(key=lambda item: item[:4])
        limit = max(1, min(request.max_results, 5))
        return FindRelatedResponse(hints=tuple(item[4] for item in hints[:limit]))

    @overload
    def get_context(
        self,
        session: SessionInfo,
        task: str,
        scope: Scope | None = None,
        *,
        mode: None = None,
        format: str = "compact",
        max_bytes: int | None = None,
        topic_ids: Sequence[str] = (),
    ) -> ContextBundle: ...

    @overload
    def get_context(
        self,
        session: SessionInfo,
        task: str,
        scope: Scope | None = None,
        *,
        mode: RetrievalMode | str,
        format: str = "compact",
        max_bytes: int | None = None,
        topic_ids: Sequence[str] = (),
    ) -> CompactContextBundle: ...

    def get_context(
        self,
        session: SessionInfo,
        task: str,
        scope: Scope | None = None,
        *,
        mode: RetrievalMode | str | None = None,
        format: str = "compact",
        max_bytes: int | None = None,
        topic_ids: Sequence[str] = (),
    ) -> ContextBundle | CompactContextBundle:
        resolved_scope = scope if isinstance(scope, Scope) else Scope.model_validate(scope or {})
        if mode is None:
            return self._legacy_context(session, task, resolved_scope)
        try:
            resolved_mode = RetrievalMode(mode)
        except ValueError as exc:
            raise ServiceError(ErrorCode.INVALID_ARGUMENT, f"unknown retrieval mode: {mode!r}") from exc
        if format != "compact":
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                "format must be 'compact' for v2 context modes",
            )
        at = self._now()
        conn = self.db.connect()
        readable_map = readable_namespaces(conn, session.agent_id, at)
        readable = set(readable_map)
        namespaces = self._compact_namespaces_from_readable(conn, readable_map, None)
        lifecycles = (
            {Lifecycle.PUBLISHED}
            if resolved_mode is RetrievalMode.VERIFIED
            else {Lifecycle.PUBLISHED, Lifecycle.DISPUTED, Lifecycle.CANDIDATE}
        )
        filters = SearchFilters(
            scope=resolved_scope,
            lifecycle=tuple(sorted(lifecycles, key=lambda lifecycle: lifecycle.value)),
            include_candidates=resolved_mode is RetrievalMode.IMMEDIATE,
        )
        max_results = min(
            int(self.config.retrieval.compact_max_results),
            int(self.config.retrieval.max_results),
        )
        budget = min(
            max_bytes if max_bytes is not None else int(self.config.retrieval.startup_bytes),
            int(self.config.retrieval.max_bytes),
        )
        watermark_placeholder = _WATERMARK_PLACEHOLDER
        floor_model = settle_response(
            CompactContextBundle(
                results=(),
                namespaces=tuple(namespaces),
                watermark=watermark_placeholder,
                retrieval_backend="fts5",
            )
        )[0]
        min_bytes = envelope_bytes(floor_model.model_dump(mode="json"))
        if budget < min_bytes:
            raise ServiceError(
                ErrorCode.INVALID_ARGUMENT,
                f"max_bytes must be at least {min_bytes} for a compact context response",
                details={"min_bytes": min_bytes},
            )
        pool_limit = max(
            min(max_results * 4, int(self.config.retrieval.work_ceiling)),
            int(self.config.retrieval.lane_pool_min),
            max_results,
        )
        pool_limit = min(pool_limit, int(self.config.retrieval.work_ceiling))
        semantic, semantic_meta = self._compact_semantic_channel(
            session,
            namespaces,
            task,
            filters,
            ScopeMatch.APPLICABLE,
            lifecycles,
            readable,
            max_results=max_results,
            at=at,
        )
        with self.db.read_transaction() as read_conn:
            readable_map = readable_namespaces(read_conn, session.agent_id, at)
            readable = set(readable_map)
            namespaces = self._compact_namespaces_from_readable(read_conn, readable_map, None)
            lexical, lexical_meta = self._gather_lexical_compact(
                read_conn,
                namespaces,
                task,
                filters,
                ScopeMatch.APPLICABLE,
                lifecycles,
                pool_limit=pool_limit,
                at=at,
            )
            fresh_semantic = self._revalidate_semantic_candidates(
                read_conn,
                semantic,
                namespaces=namespaces,
                filters=filters,
                scope_match=ScopeMatch.APPLICABLE,
                readable=readable,
                lifecycles=lifecycles,
                at=at,
            )
            candidates, meta = self._rank_compact_candidates(
                read_conn,
                lexical,
                fresh_semantic,
                filters=filters,
                scope_match=ScopeMatch.APPLICABLE,
                readable=readable,
                lifecycles=lifecycles,
                at=at,
                query=task,
                lexical_meta=lexical_meta,
                semantic_meta=semantic_meta,
                topic_ids=topic_ids,
            )
            total_candidates = len(candidates)

            def make_response(
                results: tuple[CompactResult, ...],
                _next_cursor: str | None,
                warnings: tuple[str, ...],
                incomplete: bool,
                reason: str | None,
            ) -> BaseModel:
                truncation: dict[str, Any] | bool = False
                if len(results) < total_candidates:
                    truncation = {
                        "returned": len(results),
                        "total": total_candidates,
                        "omitted": total_candidates - len(results),
                    }
                merged_warnings = list(warnings)
                if incomplete and reason and not results:
                    merged_warnings.append(f"context incomplete: {reason}")
                return settle_response(
                    CompactContextBundle(
                        results=results,
                        namespaces=tuple(namespaces),
                        watermark=watermark_placeholder,
                        truncation=truncation,
                        warnings=tuple(dict.fromkeys(merged_warnings)),
                        retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                        semantic_used=bool(meta.get("semantic_used", False)),
                        reranked=bool(meta.get("reranked", False)),
                        index_generation=meta.get("index_generation"),
                    )
                )[0]

            variants_list = [self._compact_variants(candidate) for candidate in candidates]
            revision_ids = [candidate.revision_id for candidate in candidates]
            conflict_flags = [
                bool(candidate.disputed or candidate.pending_correction) for candidate in candidates
            ]
            selected, _remaining, warnings, incomplete, reason = self._pack_compact_page(
                variants_list,
                revision_ids,
                conflict_flags,
                make_response,
                max_results=max_results,
                max_bytes=budget,
                initial_warnings=list(meta.get("warnings", [])),
                initial_incomplete=bool(meta.get("incomplete", False)),
                initial_reason=meta.get("incomplete_reason"),
                allow_cursor=False,
            )
            seq_row = read_conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM change_events").fetchone()
            last_seq = 0 if seq_row is None else int(seq_row["seq"])
            epoch = database_epoch(read_conn)
        watermark = self._mint_watermark(
            session,
            namespaces,
            {
                "kind": "context",
                "mode": resolved_mode.value,
                "scope": resolved_scope.model_dump(exclude_none=True),
            },
            last_seq,
            epoch,
            at,
        )
        truncation: dict[str, Any] | bool = False
        if len(selected) < total_candidates:
            truncation = {
                "returned": len(selected),
                "total": total_candidates,
                "omitted": total_candidates - len(selected),
            }
        final_warnings = list(warnings)
        if incomplete and reason and not selected:
            final_warnings.append(f"context incomplete: {reason}")
        final = settle_response(
            CompactContextBundle(
                results=selected,
                namespaces=tuple(namespaces),
                watermark=watermark,
                truncation=truncation,
                warnings=tuple(dict.fromkeys(final_warnings)),
                retrieval_backend=str(meta.get("retrieval_backend", "fts5")),
                semantic_used=bool(meta.get("semantic_used", False)),
                reranked=bool(meta.get("reranked", False)),
                index_generation=meta.get("index_generation"),
            )
        )[0]
        return final

        return final

    def _legacy_context(self, session: SessionInfo, task: str, scope: Scope) -> ContextBundle:
        at = self._now()
        conn = self.db.connect()
        readable = readable_namespaces(conn, session.agent_id, at)
        shared_namespaces = [
            namespace for namespace in readable if namespace_kind(conn, namespace) != PERSONAL_KIND
        ]
        filters = SearchFilters(scope=scope, lifecycle=(Lifecycle.PUBLISHED,), include_candidates=False)
        response = self._run_search(
            sorted(shared_namespaces),
            task,
            filters,
            max_results=min(5, self.config.limits.search_max_results),
            max_bytes=min(2000, self.config.limits.search_max_bytes),
            cursor=None,
            include_candidates=False,
            session=session,
            semantic=True,
        )
        return _with_token_estimate(
            ContextBundle(
                results=response.results,
                namespaces=tuple(sorted(readable)),
                approx_bytes=response.approx_bytes,
                truncated=response.truncated,
                retrieval_backend=response.retrieval_backend,
                semantic_used=response.semantic_used,
                reranked=response.reranked,
                index_generation=response.index_generation,
                warnings=response.warnings,
            )
        )

    def get_entry(
        self,
        session: SessionInfo,
        entry_id: str,
        revision_id: str | None = None,
        page: int | None = None,
        cursor: str | None = None,
    ) -> EntryDetail:
        at = self._now()
        conn = self.db.connect()
        entry = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (entry_id,)).fetchone()
        if entry is None:
            raise ServiceError(ErrorCode.NOT_FOUND, "entry not found")
        require_read(conn, session.agent_id, str(entry["namespace"]), at)
        readable = set(readable_namespaces(conn, str(session.agent_id), at))
        detail = build_entry_detail(conn, entry_id, revision_id, readable_namespaces=readable)
        if revision_id is None and detail.lifecycle in {
            Lifecycle.ARCHIVED,
            Lifecycle.SUPERSEDED,
        }:
            raise ServiceError(ErrorCode.NOT_FOUND, "entry is not currently visible")
        policy_row = conn.execute(
            "SELECT r.valid_until, rp.review_after FROM entry_revisions r "
            "LEFT JOIN revision_policy rp ON rp.revision_id = r.revision_id "
            "WHERE r.revision_id = ? AND r.entry_id = ?",
            (detail.revision_id, entry_id),
        ).fetchone()
        extra_warnings: list[str] = []
        if detail.lifecycle is Lifecycle.CANDIDATE:
            extra_warnings.append("candidate: not yet reviewed")
        if policy_row is not None:
            valid_until = _parse_optional_instant(policy_row["valid_until"])
            if valid_until is not None and valid_until <= at:
                extra_warnings.append("expired: no longer in normal recall")
            review_after = _parse_optional_instant(policy_row["review_after"])
            if review_after is not None and review_after <= at:
                extra_warnings.append("review_after date passed; revalidate")
        if extra_warnings:
            detail = detail.model_copy(
                update={"warnings": tuple(dict.fromkeys((*detail.warnings, *extra_warnings)))}
            )
        query_hash = hashlib.sha256(
            f"entry:{entry_id}:{revision_id or detail.current_revision_id}".encode()
        ).hexdigest()
        offset = _cursor_decode(cursor, query_hash) if cursor else 0
        if page is not None and page > 0:
            offset = (page - 1) * 10
        envelope_reserve = 64
        budget = max(256, self.config.limits.detail_page_bytes - envelope_reserve)
        full_bytes = len(detail.model_dump_json().encode("utf-8"))
        if full_bytes <= budget:
            return detail.model_copy(update={"approx_bytes": full_bytes})
        history = list(detail.history)[offset:]
        while history:
            candidate = detail.model_copy(update={"history": tuple(history)})
            size = len(candidate.model_dump_json().encode("utf-8"))
            if size <= budget:
                next_offset = offset + len(history)
                next_cursor = (
                    _cursor_encode(next_offset, query_hash) if next_offset < len(detail.history) else None
                )
                return candidate.model_copy(update={"next_cursor": next_cursor, "approx_bytes": size})
            history.pop()
        # Not even one history item fits alongside the base detail; return the
        # base detail without history rather than emit a non-progressing cursor.
        base = detail.model_copy(update={"history": ()})
        return base.model_copy(
            update={"next_cursor": None, "approx_bytes": len(base.model_dump_json().encode("utf-8"))}
        )

    # -- derived index maintenance ---------------------------------------
    def _vector_ready(self) -> bool:
        if not self.integrations.enabled:
            return False
        if self.config.integrations.vector.backend == "none":
            return False
        if not self.integrations.embedding.available:
            return False
        return bool(self.integrations.vector.generation_id) and bool(self.integrations.vector.available)

    def _mark_generation(self, generation: str, state: str, at: datetime) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE index_generations SET state = ?, updated_at = ? WHERE generation_id = ?",
                (state, iso(at), generation),
            )

    def _index_entry_row(self, row: sqlite3.Row) -> bool:
        """Embed and upsert one revision. Returns False when skipped."""
        namespace_kind_value = str(row["namespace_kind"])
        if not self.config.integrations.embedding.embedding_may_send(namespace_kind_value):
            return False
        lifecycle = str(row["lifecycle"])
        if lifecycle in {Lifecycle.ARCHIVED.value, Lifecycle.SUPERSEDED.value}:
            return False
        dimensions = int(self.integrations.embedding.dimensions)
        vectors = self.integrations.embedding.embed([f"{row['title']}\n{row['claim']}"])
        if not vectors or len(vectors[0]) != dimensions:
            raise ServiceError(
                ErrorCode.BACKEND_UNAVAILABLE,
                "embedding dimension does not match the vector index",
            )
        item = VectorItem(
            entry_id=str(row["entry_id"]),
            revision_id=str(row["revision_id"]),
            namespace=str(row["namespace"]),
            vector=tuple(float(value) for value in vectors[0]),
            payload={
                "entry_id": str(row["entry_id"]),
                "revision_id": str(row["revision_id"]),
                "namespace": str(row["namespace"]),
                "lifecycle": lifecycle,
                "evidence_class": str(row["evidence_class"]),
                "content_hash": str(row["content_hash"]),
                "scope": _row_scope_json(row["scope"]),
                "author_root_id": str(row["author_root_id"]),
            },
        )
        self.integrations.vector.upsert([item])
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO entry_index_state "
                "(generation_id, revision_id, backend, content_hash, indexed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    self.integrations.vector.generation_id,
                    str(row["revision_id"]),
                    self.config.integrations.vector.backend,
                    str(row["content_hash"]),
                    iso(self._now()),
                ),
            )
        return True

    def index_entry_revision(self, entry_id: str, revision_id: str) -> None:
        """Best-effort index of one current revision after a write commits."""
        conn = self.db.connect()
        try:
            identifier_row = conn.execute(
                "SELECT entry_id, revision_id, title, claim, conditions FROM entry_revisions "
                "WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            if identifier_row is not None:
                self._sync_revision_identifiers(
                    conn,
                    str(identifier_row["entry_id"]),
                    str(identifier_row["revision_id"]),
                    str(identifier_row["title"]),
                    str(identifier_row["claim"]),
                    identifier_row["conditions"],
                )
        except Exception:
            # The identifier index is derived; never fail a canonical write.
            pass
        if not self._vector_ready():
            return
        row = conn.execute(
            """
            SELECT e.entry_id, e.namespace, r.revision_id, r.lifecycle, r.evidence_class,
                   r.title, r.claim, r.scope, r.content_hash, r.author_root_id,
                   n.kind AS namespace_kind
            FROM entry_revisions r
            JOIN entries e ON e.entry_id = r.entry_id
            JOIN namespaces n ON n.name = e.namespace
            WHERE r.revision_id = ? AND e.current_revision_id = r.revision_id
            """,
            (revision_id,),
        ).fetchone()
        if row is None:
            return
        try:
            self._index_entry_row(row)
        except Exception:
            # A derived index never fails a canonical write.
            return

    def remove_from_vector(self, entry_id: str) -> str | None:
        """Delete an entry from the derived index. Returns a warning on failure."""
        with contextlib.suppress(Exception), self.db.transaction() as conn:
            conn.execute("DELETE FROM entry_identifiers WHERE entry_id = ?", (entry_id,))
        try:
            if not self.integrations.enabled:
                return None
            if self.config.integrations.vector.backend == "none":
                return None
            self.integrations.vector.delete([entry_id])
            with self.db.transaction() as conn:
                conn.execute(
                    "DELETE FROM entry_index_state WHERE revision_id IN "
                    "(SELECT revision_id FROM entry_revisions WHERE entry_id = ?)",
                    (entry_id,),
                )
        except ServiceError as exc:
            return f"vector index cleanup failed: {exc.code.value}"
        except Exception:
            return "vector index cleanup failed: INTERNAL"
        return None

    def index_rebuild(self) -> dict[str, Any]:
        at = self._now()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM entry_fts")
            conn.execute("DELETE FROM entry_identifiers")
            rows = conn.execute(
                "SELECT e.entry_id, r.revision_id, r.title, r.claim, r.conditions, r.tags "
                "FROM entry_revisions r JOIN entries e ON e.entry_id = r.entry_id"
            ).fetchall()
            identifier_rows: list[tuple[str, str, str, str]] = []
            for row in rows:
                conn.execute(
                    "INSERT INTO entry_fts (entry_id, revision_id, title, claim, conditions, tags) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(row["entry_id"]),
                        str(row["revision_id"]),
                        str(row["title"]),
                        str(row["claim"]),
                        row["conditions"],
                        str(row["tags"]),
                    ),
                )
                entry_id = str(row["entry_id"])
                revision_id = str(row["revision_id"])
                tokens = self._identifier_field_tokens(
                    str(row["title"]), str(row["claim"]), row["conditions"]
                )
                identifier_rows.extend(
                    (token, revision_id, entry_id, field_name) for token, field_name in sorted(tokens.items())
                )
            if identifier_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO entry_identifiers (token, revision_id, entry_id, field) "
                    "VALUES (?, ?, ?, ?)",
                    identifier_rows,
                )
            conn.execute(
                "INSERT INTO audit_events (ts, actor_agent_id, action, object_type, object_id, details) "
                "VALUES (?, NULL, 'index.rebuild', 'fts', NULL, ?)",
                (iso(at), json.dumps({"indexed": len(rows)})),
            )
        fts_count = len(rows)
        backend = self.config.integrations.vector.backend
        if not self.integrations.enabled or backend == "none" or not self.integrations.embedding.available:
            return {"generation": None, "backend": backend, "indexed": fts_count}
        return self._rebuild_vector(fts_count)

    def _rebuild_vector(self, fts_count: int) -> dict[str, Any]:
        embedding = self.integrations.embedding
        vector = self.integrations.vector
        backend = self.config.integrations.vector.backend
        model = embedding.model
        dimensions = int(embedding.dimensions)
        at = self._now()
        generation = ""
        try:
            generation = vector.ensure_generation(model, dimensions)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE index_generations SET state = 'stale', updated_at = ? "
                    "WHERE backend = ? AND state = 'ready' AND generation_id != ?",
                    (iso(at), backend, generation),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO index_generations "
                    "(generation_id, backend, model, dimensions, state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'building', ?, ?)",
                    (generation, backend, model, dimensions, iso(at), iso(at)),
                )
            conn = self.db.connect()
            rows = conn.execute(
                """
                SELECT e.entry_id, e.namespace, r.revision_id, r.lifecycle, r.evidence_class,
                       r.title, r.claim, r.scope, r.content_hash, r.author_root_id,
                       n.kind AS namespace_kind
                FROM entry_revisions r
                JOIN entries e ON e.entry_id = r.entry_id
                JOIN namespaces n ON n.name = e.namespace
                WHERE r.lifecycle NOT IN ('archived', 'superseded')
                ORDER BY r.created_at
                """
            ).fetchall()
            batch_size = max(1, int(self.config.integrations.embedding.batch_size))
            indexed = 0
            skipped_private = 0
            batches = 0
            pending: list[sqlite3.Row] = []
            for row in rows:
                if not self.config.integrations.embedding.embedding_may_send(str(row["namespace_kind"])):
                    skipped_private += 1
                    continue
                pending.append(row)
            for start in range(0, len(pending), batch_size):
                chunk = pending[start : start + batch_size]
                if not self._index_entry_chunk(chunk, generation):
                    continue
                indexed += len(chunk)
                batches += 1
            self._mark_generation(generation, "ready", self._now())
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO audit_events "
                    "(ts, actor_agent_id, action, object_type, object_id, details) "
                    "VALUES (?, NULL, 'index.rebuild', ?, NULL, ?)",
                    (
                        iso(self._now()),
                        backend,
                        json.dumps(
                            {
                                "generation": generation,
                                "indexed": indexed,
                                "skipped_private": skipped_private,
                                "batches": batches,
                            }
                        ),
                    ),
                )
            return {
                "generation": generation,
                "indexed": indexed,
                "skipped_private": skipped_private,
                "batches": batches,
                "backend": backend,
            }
        except Exception as exc:
            if generation:
                with contextlib.suppress(Exception):
                    self._mark_generation(generation, "failed", self._now())
            if isinstance(exc, ServiceError) and exc.code is ErrorCode.BACKEND_UNAVAILABLE:
                raise
            raise ServiceError(
                ErrorCode.BACKEND_UNAVAILABLE,
                "vector index rebuild failed",
            ) from exc

    def _index_entry_chunk(self, chunk: list[sqlite3.Row], generation: str) -> bool:
        dimensions = int(self.integrations.embedding.dimensions)
        texts = [f"{row['title']}\n{row['claim']}" for row in chunk]
        vectors = self.integrations.embedding.embed(texts)
        if len(vectors) != len(chunk):
            raise ServiceError(
                ErrorCode.BACKEND_UNAVAILABLE,
                "embedding returned the wrong number of vectors",
            )
        items: list[VectorItem] = []
        for row, vector in zip(chunk, vectors, strict=True):
            if len(vector) != dimensions:
                raise ServiceError(
                    ErrorCode.BACKEND_UNAVAILABLE,
                    "embedding dimension does not match the vector index",
                )
            items.append(
                VectorItem(
                    entry_id=str(row["entry_id"]),
                    revision_id=str(row["revision_id"]),
                    namespace=str(row["namespace"]),
                    vector=tuple(float(value) for value in vector),
                    payload={
                        "entry_id": str(row["entry_id"]),
                        "revision_id": str(row["revision_id"]),
                        "namespace": str(row["namespace"]),
                        "lifecycle": str(row["lifecycle"]),
                        "evidence_class": str(row["evidence_class"]),
                        "content_hash": str(row["content_hash"]),
                        "scope": _row_scope_json(row["scope"]),
                        "author_root_id": str(row["author_root_id"]),
                    },
                )
            )
        self.integrations.vector.upsert(items)
        conn = self.db.connect()
        with self.db.transaction():
            for row in chunk:
                conn.execute(
                    "INSERT OR REPLACE INTO entry_index_state "
                    "(generation_id, revision_id, backend, content_hash, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        generation,
                        str(row["revision_id"]),
                        self.config.integrations.vector.backend,
                        str(row["content_hash"]),
                        iso(self._now()),
                    ),
                )
        return True


def _row_scope_json(value: object) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _publish_phase_c_models() -> None:
    """Expose Phase C retrieval models through ``knowlage_mcp.models``.

    Persistence owns the frozen model module and did not include the Phase C
    additions; attaching them when missing keeps downstream imports aligned
    without editing the T2-owned file.
    """
    from . import models as _models

    for name, value in (
        ("RetrievalMode", RetrievalMode),
        ("CompactResult", CompactResult),
        ("CompactContextBundle", CompactContextBundle),
        ("SearchCompactRequest", SearchCompactRequest),
        ("CompactSearchResponse", CompactSearchResponse),
        ("RelatedHint", RelatedHint),
        ("FindRelatedRequest", FindRelatedRequest),
        ("FindRelatedResponse", FindRelatedResponse),
    ):
        if not hasattr(_models, name):
            setattr(_models, name, value)


_publish_phase_c_models()


__all__ = [
    "CompactContextBundle",
    "CompactResult",
    "CompactSearchResponse",
    "FindRelatedRequest",
    "FindRelatedResponse",
    "RelatedHint",
    "RetrievalManager",
    "RetrievalMode",
    "SearchCompactRequest",
    "fts_query",
    "hydrate_compact_results",
    "like_pattern",
    "tokenize",
]
