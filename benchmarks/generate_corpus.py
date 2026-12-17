# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Deterministic synthetic JSONL generator for the retrieval benchmark.

The generator is seeded, offline, and independent of wall-clock time. Every
compiler, version, host, component, and token is fictional. ``run_bench.py``
loads the output through the real service layer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

KINDS = (
    "failure",
    "observation",
    "procedure",
    "decision",
    "preference",
    "instruction",
    "hypothesis",
    "task_summary",
)
NAMESPACES = (
    ("shared", 0.68),
    ("project-atlas", 0.14),
    ("project-borealis", 0.10),
    ("personal", 0.08),
)
COMPONENTS = ("aurora-rt", "nova-kern", "helix-fft", "atlas-build")
REPOSITORIES = {
    "aurora-rt": "fictive/aurora",
    "nova-kern": "fictive/nova",
    "helix-fft": "fictive/helix",
    "atlas-build": "fictive/atlas",
}
VERSIONS = (
    "toolkit 2.2-fictive",
    "toolkit 3.0-fictive",
    "nova-kern 3.0-fictive",
    "helix 4.1-fictive",
)
COMPILERS = ("nvcc 12.4-fictive", "hipcc 6.2-fictive", "g++ 14.3-fictive")
BACKENDS = ("cuda", "hip", "sycl", "openmp")
HOSTS = ("node-orion-07", "node-vega-02", "node-lyra-11", "node-castor-04")
FEATURES = (
    "kernel cache",
    "full-text index",
    "async copy",
    "collective reduce",
    "fft plan",
    "build cache",
    "offload registry",
)
PROFILES = ("release", "debug", "sanitize")
ERRORS = (
    "nvcc fatal : Unsupported gpu architecture 'compute_90'",
    "hipcc: error: unknown argument: '-fno-gpu-rdc'",
    "g++: error: unrecognized command-line option '-march=native+avx512'",
    "ld: undefined reference to `__cudaRegisterFatBinaryEnd'",
    "CMake Error: No CMAKE_CUDA_COMPILER could be found",
    "ModuleNotFoundError: No module named 'fictive_rt'",
)


def _namespace(rng: random.Random) -> str:
    names = [name for name, _ in NAMESPACES]
    weights = [weight for _, weight in NAMESPACES]
    return rng.choices(names, weights=weights, k=1)[0]


def _scope(rng: random.Random, component: str) -> dict[str, str]:
    scope: dict[str, str] = {"repository": REPOSITORIES[component]}
    optional = (
        ("version", VERSIONS),
        ("compiler", COMPILERS),
        ("backend", BACKENDS),
        ("host", HOSTS),
    )
    for field, values in optional:
        if rng.random() < 0.55:
            scope[field] = rng.choice(values)
    if rng.random() < 0.20:
        scope["project"] = "atlas-build"
    if rng.random() < 0.10:
        scope["commit"] = f"fictive-commit-{rng.randrange(10_000):04d}"
    return scope


def _claim(rng: random.Random, index: int, component: str, kind: str, probe: str) -> tuple[str, str]:
    feature = rng.choice(FEATURES)
    host = rng.choice(HOSTS)
    profile = rng.choice(PROFILES)
    error = rng.choice(ERRORS)
    if kind == "failure":
        claim = (
            f"{error} while building {component}; row {probe} reproduced it on {host} with profile {profile}."
        )
        title = f"{component} failure {error.split(':')[0][:28]} {probe}"
    elif kind == "procedure":
        claim = (
            f"Run `{component}ctl rebuild --profile {profile}` to regenerate the {feature} "
            f"for {component}; row {probe} documents the command."
        )
        title = f"{component} rebuild procedure {probe}"
    elif kind == "observation":
        claim = (
            f"On {host}, {component} reports a stale {feature} after an interrupted copy; "
            f"row {probe} reproduces the observation."
        )
        title = f"{component} {feature} observation {probe}"
    elif kind == "decision":
        claim = (
            f"Pin {component} for the {profile} build until the {feature} migration lands; "
            f"row {probe} records the decision."
        )
        title = f"{component} version pin decision {probe}"
    elif kind == "preference":
        claim = (
            f"Prefer dedicated hosts when comparing {component} {feature} timings; "
            f"row {probe} notes the preference."
        )
        title = f"{component} timing preference {probe}"
    elif kind == "instruction":
        claim = (
            f"Never enable the {feature} on {host} during {profile} runs of {component}; "
            f"row {probe} records the instruction."
        )
        title = f"{component} host instruction {probe}"
    elif kind == "hypothesis":
        claim = (
            f"{component} latency grows when the {feature} is enabled with "
            f"{rng.choice(BACKENDS)}; row {probe} is an untested hypothesis."
        )
        title = f"{component} latency hypothesis {probe}"
    else:
        claim = (
            f"Migrated {component} to the {profile} profile; the {feature} now uses "
            f"{rng.choice(BACKENDS)} and row {probe} summarizes the task."
        )
        title = f"{component} migration summary {probe}"
    return title, claim


def generate_entries(count: int, seed: int = 7) -> Iterator[dict[str, object]]:
    """Yield ``count`` reproducible synthetic entries."""
    if count < 1:
        raise ValueError("count must be positive")
    rng = random.Random(seed)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(count):
        component = rng.choice(COMPONENTS)
        kind = KINDS[index % len(KINDS)]
        probe = f"probe{index:08d}"
        title, claim = _claim(rng, index, component, kind, probe)
        observed = base + timedelta(seconds=index)
        yield {
            "id": f"bench{index:08d}",
            "namespace": _namespace(rng),
            "kind": kind,
            "title": title,
            "claim": claim,
            "conditions": f"Synthetic benchmark row {index}; use only with the stated scope.",
            "scope": _scope(rng, component),
            "tags": [component, kind, rng.choice(BACKENDS)],
            "lifecycle": "published",
            "evidence_class": "operator_confirmed",
            "observed_at": observed.isoformat().replace("+00:00", "Z"),
            "valid_from": None,
            "valid_until": None,
            "supersedes": [],
            "contradicts": [],
            "sensitivity": "normal",
            "probe": probe,
        }


#: Deterministic tiers required by guide section 11.
TIER_SIZES = (1_600, 10_000, 100_000)

#: Fixed evaluation instant so expired entries are deterministic and the
#: benchmark service can inject the same UTC clock instead of wall-clock time.
REFERENCE_NOW = datetime(2026, 6, 1, tzinfo=UTC)

#: One role cycle per ten entries. Base roles keep their dependants in the
#: same cycle, so a contradiction or correction pair never crosses a split.
CYCLE = 10
ROLE_IDENTIFIER = 0
ROLE_NEAR_DUPLICATE = 1
ROLE_CONTRADICTION_A = 2
ROLE_CONTRADICTION_B = 3
ROLE_CORRECTION_BASE = 4
ROLE_CORRECTION_CANDIDATE = 5
ROLE_PENDING_CANDIDATE = 6
ROLE_EXPIRED = 7
ROLE_DISTRACTOR = 8

#: Synthetic verification bases for tiered rows, mapped to guide section 4.3.
#: Each entry pairs the stored evidence class with kind values consistent with
#: that evidence basis:
#:
#:   operator_confirmed -> operator-confirmed preference/decision/instruction
#:                         (E=1.00 row); technical claims are never labelled
#:                         operator_confirmed because operator approval cannot
#:                         substitute for a documented technical check.
#:   source_checked     -> independently source-checked technical claim (E=0.70).
#:   reproduced         -> independently reproduced technical claim (E=0.90).
#:   unverified         -> unverified hypothesis (E=0.10) or an agent report
#:                         without a documented check (E=0.25).
#:
#: The basis rotates by (cycle + role), so every published structural role has
#: the same evidence-class distribution: gold roles are not systematically
#: weaker or stronger than distractor roles.
EVIDENCE_BASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("operator_confirmed", ("preference", "decision", "instruction")),
    ("source_checked", ("observation", "procedure", "task_summary", "failure")),
    ("reproduced", ("observation", "procedure", "failure")),
    ("unverified", ("hypothesis",)),
    ("unverified", ("failure", "observation", "procedure", "task_summary")),
)


def _tier_kind_and_evidence(index: int) -> tuple[str, str]:
    """Derive a deterministic kind and spec-consistent evidence class.

    The class comes from the synthetic provenance basis, and the kind is drawn
    from the kinds that match that basis. Candidate and near-duplicate overrides
    are applied by :func:`iter_tier_entries`.
    """
    role = index % CYCLE
    cycle_number = index // CYCLE
    evidence_class, kinds = EVIDENCE_BASES[(cycle_number + role) % len(EVIDENCE_BASES)]
    kind = kinds[(cycle_number // len(EVIDENCE_BASES)) % len(kinds)]
    return kind, evidence_class


SPLIT_TUNING = "tuning"
SPLIT_HELD_OUT = "held-out"
QUERY_SPLITS = (SPLIT_TUNING, SPLIT_HELD_OUT)

#: Query family names are disjoint between tuning and held-out sets. Target
#: entries are also partitioned by cycle so held-out labels never overlap the
#: tuning query families.
TUNING_FAMILIES = (
    "tuning.exact_identifier",
    "tuning.near_duplicate",
    "tuning.contradicting_scope",
    "tuning.correction_pair",
    "tuning.correction_verified",
    "tuning.pending_candidate",
    "tuning.pending_verified",
    "tuning.expired_exclusion",
    "tuning.phrase",
    "tuning.unanswerable",
)
HELD_OUT_FAMILIES = (
    "heldout.exact_identifier",
    "heldout.near_duplicate",
    "heldout.contradicting_scope",
    "heldout.correction_pair",
    "heldout.correction_verified",
    "heldout.pending_candidate",
    "heldout.pending_verified",
    "heldout.expired_exclusion",
    "heldout.phrase",
    "heldout.unanswerable",
)
UNANSWERABLE_CATEGORIES = ("unanswerable", "expired_entry", "verified_excludes_candidate")
READABLE_TIER_NAMESPACES = ("shared", "project-atlas", "project-borealis")


def _split_for_index(index: int) -> str:
    return SPLIT_TUNING if (index // CYCLE) % 2 == 0 else SPLIT_HELD_OUT


def _split_key(split: str) -> str:
    return "tuning" if split == SPLIT_TUNING else "heldout"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _tier_row(
    *,
    index: int,
    seed: int,
    rng: random.Random,
    role: int,
    title: str,
    claim: str,
    component: str,
    kind: str,
    lifecycle: str,
    evidence_class: str,
    scope: dict[str, str],
    observed_at: datetime,
    valid_until: datetime | None = None,
    supersedes: list[str] | None = None,
    contradicts: list[str] | None = None,
    namespace: str | None = None,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    probe = f"probe{index:08d}"
    row: dict[str, object] = {
        "id": f"bench{index:08d}",
        "namespace": namespace if namespace is not None else _namespace(rng),
        "kind": kind,
        "title": title,
        "claim": claim,
        "conditions": f"Synthetic tier row {index}; use only with the stated scope.",
        "scope": scope,
        "tags": [component, kind, rng.choice(BACKENDS)],
        "lifecycle": lifecycle,
        "evidence_class": evidence_class,
        "observed_at": _iso(observed_at),
        "valid_from": None,
        "valid_until": _iso(valid_until) if valid_until is not None else None,
        "supersedes": supersedes or [],
        "contradicts": contradicts or [],
        "sensitivity": "normal",
        "probe": probe,
        "tier": "tiered",
        "tier_seed": seed,
        "tier_role": role,
        "target_split": _split_for_index(index),
        "topics": [f"project/{component}"],
    }
    if extra:
        row.update(extra)
    return row


def iter_tier_entries(
    count: int,
    seed: int,
    *,
    targets: list[dict[str, Any]] | None = None,
) -> Iterator[dict[str, object]]:
    """Yield the deterministic tiered corpus with distractors and edge roles.

    The public legacy :func:`generate_entries` stream is left untouched so the
    small corpus gates keep their exact inputs. This stream adds near
    duplicates, contradicting scopes, pending corrections, expired entries and
    exact identifiers while remaining deterministic for a given count and seed.

    When ``targets`` is supplied, lightweight label target records are appended
    for the query builder. Rows are yielded in index order; every dependency
    (``supersedes``/``contradicts``) points to an earlier row.
    """
    if count < 1:
        raise ValueError("count must be positive")
    rng = random.Random(seed)
    base_time = datetime(2026, 1, 1, tzinfo=UTC)
    cycle: dict[str, Any] = {}
    for index in range(count):
        role = index % CYCLE
        component = rng.choice(COMPONENTS)
        observed = base_time + timedelta(seconds=index)
        split = _split_for_index(index)
        cycle_start = index - role
        scope = _scope(rng, component)
        entry_id = f"bench{index:08d}"
        probe = f"probe{index:08d}"

        if role == ROLE_IDENTIFIER or not cycle or cycle.get("start") != cycle_start:
            # Start a new deterministic cycle. This branch also self-heals if a
            # caller starts from an arbitrary index in future extensions.
            feature = rng.choice(FEATURES)
            topic_token = f"top{cycle_start:08d}"
            phrase = f"{component} {feature} policy {topic_token}"
            identifier = f"IDENT-{index:08d}"
            kind, evidence_class = _tier_kind_and_evidence(index)
            cycle = {
                "start": cycle_start,
                "component": component,
                "feature": feature,
                "topic_token": topic_token,
                "phrase": phrase,
                "scope": scope,
                "base_id": entry_id,
                "base_identifier": identifier,
                "base_kind": kind,
                "base_evidence_class": evidence_class,
                "split": split,
            }
            title = f"{identifier} {phrase}"
            claim = (
                f"Exact identifier {identifier} records that {phrase} uses the "
                f"documented {role} configuration; row {probe}."
            )
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=component,
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=scope,
                observed_at=observed,
                extra={"identifier": identifier, "topic_phrase": phrase},
            )
            cycle["namespace"] = str(row["namespace"])
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "identifier",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": identifier,
                        "phrase": phrase,
                        "scope": scope,
                        "base_id": None,
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        # Roles below depend on the cycle base created above.
        feature = str(cycle["feature"])
        phrase = str(cycle["phrase"])
        base_id = str(cycle["base_id"])
        base_identifier = str(cycle["base_identifier"])
        topic_token = str(cycle["topic_token"])
        base_scope = dict(cycle["scope"])
        if role == ROLE_NEAR_DUPLICATE:
            # Same source lineage as the cycle base cannot establish independent
            # verification (section 4.3), so the near duplicate inherits the
            # base's demonstrated evidence basis instead of claiming its own.
            kind = str(cycle["base_kind"])
            evidence_class = str(cycle["base_evidence_class"])
        else:
            kind, evidence_class = _tier_kind_and_evidence(index)

        if role == ROLE_NEAR_DUPLICATE:
            variant = f"near-duplicate wording variant {probe}"
            title = f"Near duplicate variant {probe} of {phrase}"
            claim = (
                f"{phrase} uses a closely related configuration; {variant} "
                f"reproduces the same topic with slightly different wording."
            )
            row_scope = dict(base_scope)
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=str(cycle["component"]),
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=row_scope,
                observed_at=observed,
                namespace=str(cycle.get("namespace")) if cycle.get("namespace") else None,
                extra={
                    "near_duplicate_of": base_id,
                    "topic_phrase": phrase,
                    "identifier": f"NEAR-{index:08d}",
                },
            )
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "near_duplicate",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"NEAR-{index:08d}",
                        "phrase": phrase,
                        "scope": row_scope,
                        "base_id": base_id,
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        if role == ROLE_CONTRADICTION_A:
            contra_scope = dict(base_scope)
            contra_scope["repository"] = REPOSITORIES[str(cycle["component"])]
            contra_scope["version"] = VERSIONS[0]
            contra_token = f"contra{cycle_start:08d}"
            # Keep the contradiction phrase disjoint from the base/near-duplicate
            # topic phrase so the near_duplicate query has a unique gold identity.
            contra_phrase = f"{cycle['component']} {feature} contradiction scope {contra_token}"
            title = f"{contra_phrase} on {contra_scope['version']}"
            claim = (
                f"{contra_phrase}: on {contra_scope['version']} the documented "
                f"{feature} behavior holds; row {probe} records this scope."
            )
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=str(cycle["component"]),
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=contra_scope,
                observed_at=observed,
                namespace=str(cycle.get("namespace")) if cycle.get("namespace") else None,
                extra={"topic_phrase": contra_phrase, "identifier": f"CONTRA-{index:08d}"},
            )
            cycle["contra_a"] = {
                "entry_id": entry_id,
                "identifier": f"CONTRA-{index:08d}",
                "phrase": contra_phrase,
                "scope": contra_scope,
                "namespace": str(row["namespace"]),
            }
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "contradiction_a",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"CONTRA-{index:08d}",
                        "phrase": contra_phrase,
                        "scope": contra_scope,
                        "base_id": None,
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        if role == ROLE_CONTRADICTION_B:
            contra_a = cycle.get("contra_a") or {
                "entry_id": base_id,
                "identifier": base_identifier,
                "phrase": f"{phrase} contradiction",
                "scope": base_scope,
            }
            contra_b_scope = dict(contra_a["scope"])
            contra_b_scope["version"] = VERSIONS[1]
            contra_phrase = str(contra_a["phrase"])
            title = f"{contra_phrase} on {contra_b_scope['version']}"
            claim = (
                f"{contra_phrase}: on {contra_b_scope['version']} the documented "
                f"{feature} behavior is contradicted; row {probe} records the "
                f"opposite scope and must not apply to the other version."
            )
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=str(cycle["component"]),
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=contra_b_scope,
                observed_at=observed,
                contradicts=[str(contra_a["entry_id"])],
                namespace=str(contra_a.get("namespace")) if contra_a.get("namespace") else None,
                extra={
                    "topic_phrase": contra_phrase,
                    "identifier": f"CONTRA-{index:08d}",
                },
            )
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "contradiction_b",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"CONTRA-{index:08d}",
                        "phrase": contra_phrase,
                        "scope": contra_b_scope,
                        "base_id": str(contra_a["entry_id"]),
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        if role == ROLE_CORRECTION_BASE:
            correction_token = f"fix{cycle_start:08d}"
            correction_phrase = f"{component} {feature} corrected workflow {correction_token}"
            title = f"Correction base {correction_token} {feature}"
            claim = (
                f"Published baseline for {correction_phrase}; row {probe} records "
                f"the current workflow before a pending correction."
            )
            row_scope = dict(base_scope)
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=component,
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=row_scope,
                observed_at=observed,
                namespace=str(cycle.get("namespace")) if cycle.get("namespace") else None,
                extra={"topic_phrase": correction_phrase, "identifier": f"FIXBASE-{index:08d}"},
            )
            cycle["corr_base"] = {
                "entry_id": entry_id,
                "phrase": correction_phrase,
                "scope": row_scope,
                "token": correction_token,
                "namespace": str(row["namespace"]),
            }
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "correction_base",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"FIXBASE-{index:08d}",
                        "phrase": correction_phrase,
                        "scope": row_scope,
                        "base_id": None,
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        if role == ROLE_CORRECTION_CANDIDATE:
            corr_base = cycle.get("corr_base") or {
                "entry_id": base_id,
                "phrase": f"{phrase} corrected workflow",
                "scope": base_scope,
                "token": f"fix{cycle_start:08d}",
            }
            correction_phrase = str(corr_base["phrase"])
            correction_token = str(corr_base["token"])
            title = f"Pending correction {correction_token} {feature}"
            claim = (
                f"Pending correction for {correction_phrase}; row {probe} proposes "
                f"the replacement workflow and remains an unverified candidate."
            )
            row_scope = dict(corr_base["scope"])
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=str(cycle["component"]),
                kind="procedure",
                lifecycle="candidate",
                evidence_class="unverified",
                scope=row_scope,
                observed_at=observed,
                supersedes=[str(corr_base["entry_id"])],
                namespace=str(corr_base.get("namespace")) if corr_base.get("namespace") else None,
                extra={
                    "topic_phrase": correction_phrase,
                    "identifier": f"FIXCAND-{index:08d}",
                },
            )
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "correction_candidate",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"FIXCAND-{index:08d}",
                        "phrase": correction_phrase,
                        "scope": row_scope,
                        "base_id": str(corr_base["entry_id"]),
                        "candidate_id": entry_id,
                        "kind": "procedure",
                    }
                )
            yield row
            continue

        if role == ROLE_PENDING_CANDIDATE:
            pending_token = f"pend{cycle_start:08d}"
            pending_phrase = f"{component} {feature} pending finding {pending_token}"
            title = f"Pending candidate {pending_token} {feature}"
            claim = (
                f"Pending candidate for {pending_phrase}; row {probe} is an "
                f"unverified observation awaiting independent review."
            )
            row_scope = dict(base_scope)
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=component,
                kind="observation",
                lifecycle="candidate",
                evidence_class="unverified",
                scope=row_scope,
                observed_at=observed,
                namespace=str(cycle.get("namespace")) if cycle.get("namespace") else None,
                extra={"topic_phrase": pending_phrase, "identifier": f"PENDING-{index:08d}"},
            )
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "pending_candidate",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": f"PENDING-{index:08d}",
                        "phrase": pending_phrase,
                        "scope": row_scope,
                        "base_id": None,
                        "candidate_id": entry_id,
                        "kind": "observation",
                    }
                )
            yield row
            continue

        if role == ROLE_EXPIRED:
            stale_identifier = f"STALE-{index:08d}"
            expired_until = REFERENCE_NOW - timedelta(days=1)
            title = f"Expired entry {stale_identifier} {component}"
            claim = (
                f"Expired entry {stale_identifier} states that {component} used "
                f"the retired {feature} path; row {probe} is hard-expired before "
                f"the benchmark reference instant."
            )
            row = _tier_row(
                index=index,
                seed=seed,
                rng=rng,
                role=role,
                title=title,
                claim=claim,
                component=component,
                kind=kind,
                lifecycle="published",
                evidence_class=evidence_class,
                scope=scope,
                observed_at=observed,
                valid_until=expired_until,
                extra={"identifier": stale_identifier, "expired": True},
            )
            if targets is not None:
                targets.append(
                    {
                        "entry_id": entry_id,
                        "index": index,
                        "role": "expired_entry",
                        "split": split,
                        "namespace": str(row["namespace"]),
                        "identifier": stale_identifier,
                        "phrase": f"expired entry {stale_identifier} {component}",
                        "scope": scope,
                        "base_id": None,
                        "candidate_id": None,
                        "kind": kind,
                    }
                )
            yield row
            continue

        # Ordinary published distractors (roles 8 and 9).
        distractor_token = f"dist{index:08d}"
        distractor_phrase = f"{component} {feature} background noise {distractor_token}"
        title = f"Distractor {distractor_token} {component} {feature}"
        claim = (
            f"Distractor row {probe} describes unrelated {component} behavior for "
            f"{feature}; {distractor_phrase} should not answer identifier or "
            f"correction queries."
        )
        row = _tier_row(
            index=index,
            seed=seed,
            rng=rng,
            role=role,
            title=title,
            claim=claim,
            component=component,
            kind=kind,
            lifecycle="published",
            evidence_class=evidence_class,
            scope=scope,
            observed_at=observed,
            extra={"identifier": f"DIST-{index:08d}", "topic_phrase": distractor_phrase},
        )
        if targets is not None:
            targets.append(
                {
                    "entry_id": entry_id,
                    "index": index,
                    "role": "distractor",
                    "split": split,
                    "namespace": str(row["namespace"]),
                    "identifier": f"DIST-{index:08d}",
                    "phrase": distractor_phrase,
                    "scope": scope,
                    "base_id": None,
                    "candidate_id": None,
                    "kind": kind,
                }
            )
        yield row


def _query_record(
    *,
    query_id: str,
    split: str,
    family: str,
    category: str,
    text: str,
    mode: str,
    answerable: bool,
    expected_entry_ids: list[str] | None = None,
    expected_roles: dict[str, str] | None = None,
    forbidden_entry_ids: list[str] | None = None,
    related_entry_ids: list[str] | None = None,
    filters: dict[str, Any] | None = None,
    expects_pending_warning: bool = False,
) -> dict[str, Any]:
    return {
        "id": query_id,
        "split": split,
        "family": family,
        "category": category,
        "query": text,
        "mode": mode,
        "filters": filters or {},
        "answerable": answerable,
        "expected_entry_ids": expected_entry_ids or [],
        "expected_roles": expected_roles or {},
        "forbidden_entry_ids": forbidden_entry_ids or [],
        "related_entry_ids": related_entry_ids or [],
        "expects_pending_warning": expects_pending_warning,
    }


def _category_weights() -> dict[str, float]:
    return {
        "exact_identifier": 0.20,
        "near_duplicate": 0.08,
        "contradicting_scope": 0.16,
        "correction": 0.08,
        "correction_verified": 0.06,
        "pending_candidate": 0.10,
        "verified_excludes_candidate": 0.05,
        "expired_entry": 0.08,
        "phrase": 0.07,
        "unanswerable": 0.12,
    }


def _family_for(split: str, category: str) -> str:
    families = TUNING_FAMILIES if split == SPLIT_TUNING else HELD_OUT_FAMILIES
    # Families preserve the split prefix and the category suffix.
    suffix = {
        "exact_identifier": "exact_identifier",
        "near_duplicate": "near_duplicate",
        "contradicting_scope": "contradicting_scope",
        "correction": "correction_pair",
        "correction_verified": "correction_verified",
        "pending_candidate": "pending_candidate",
        "verified_excludes_candidate": "pending_verified",
        "expired_entry": "expired_exclusion",
        "phrase": "phrase",
        "unanswerable": "unanswerable",
    }[category]
    return next(family for family in families if family.endswith("." + suffix))


def _build_query_pools(
    targets: list[dict[str, Any]],
    count: int,
    seed: int,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Build deterministic query pools per split and category."""
    pools: dict[str, dict[str, list[dict[str, Any]]]] = {
        split: {category: [] for category in _category_weights()} for split in QUERY_SPLITS
    }
    by_id = {str(target["entry_id"]): target for target in targets}
    contra_b_by_a: dict[str, str] = {}
    correction_candidate_by_base: dict[str, str] = {}
    for target in targets:
        if target["role"] == "contradiction_b":
            contra_b_by_a[str(target["base_id"])] = str(target["entry_id"])
        elif target["role"] == "correction_candidate":
            correction_candidate_by_base[str(target["base_id"])] = str(target["entry_id"])

    def add(
        split: str,
        category: str,
        *,
        family_suffix: str | None = None,
        **kwargs: Any,
    ) -> None:
        if family_suffix is None:
            family = _family_for(split, category)
        else:
            families = TUNING_FAMILIES if split == SPLIT_TUNING else HELD_OUT_FAMILIES
            family = next(f for f in families if f.endswith("." + family_suffix))
        pools[split][category].append(
            _query_record(
                query_id="",
                split=split,
                family=family,
                category=category,
                **kwargs,
            )
        )

    for target in targets:
        # Readers in the acceptance harness can read shared and project
        # namespaces; personal entries stay as unqueried privacy fixtures.
        if str(target["namespace"]) not in READABLE_TIER_NAMESPACES:
            continue
        split = str(target["split"])
        role = str(target["role"])
        entry_id = str(target["entry_id"])
        identifier = str(target["identifier"])
        phrase = str(target["phrase"])
        scope = dict(target["scope"])

        if role == "identifier":
            add(
                split,
                "exact_identifier",
                text=identifier,
                mode="verified",
                answerable=True,
                expected_entry_ids=[entry_id],
                expected_roles={entry_id: "published"},
            )
        elif role == "near_duplicate":
            base_id = str(target["base_id"])
            base_target = by_id.get(base_id)
            if base_target is not None and str(base_target["namespace"]) in READABLE_TIER_NAMESPACES:
                add(
                    split,
                    "near_duplicate",
                    text=phrase,
                    mode="verified",
                    answerable=True,
                    expected_entry_ids=[base_id],
                    expected_roles={base_id: "published"},
                    # The near-duplicate fixture shares the base topic phrase and
                    # scope. It is judged relevant for precision, but recall still
                    # requires the base as the unique gold identity.
                    related_entry_ids=[entry_id],
                )
        elif role in {"contradiction_a", "contradiction_b"}:
            base_id = str(target["base_id"])
            other_id: str | None = None
            if role == "contradiction_a":
                other_id = contra_b_by_a.get(entry_id)
            else:
                other_id = base_id if base_id in by_id else None
            add(
                split,
                "contradicting_scope",
                text=phrase,
                mode="verified",
                answerable=True,
                expected_entry_ids=[entry_id],
                expected_roles={entry_id: "published"},
                forbidden_entry_ids=[other_id] if other_id else [],
                filters={"scope": scope},
            )
        elif role == "correction_base":
            candidate_id = correction_candidate_by_base.get(entry_id)
            candidate_target = by_id.get(candidate_id) if candidate_id else None
            if (
                candidate_id
                and candidate_target
                and (str(candidate_target["namespace"]) in READABLE_TIER_NAMESPACES)
            ):
                add(
                    split,
                    "correction",
                    text=phrase,
                    mode="immediate",
                    answerable=True,
                    expected_entry_ids=[entry_id, candidate_id],
                    expected_roles={entry_id: "published", candidate_id: "candidate"},
                    filters={"scope": scope},
                )
                add(
                    split,
                    "correction_verified",
                    text=phrase,
                    mode="verified",
                    answerable=True,
                    expected_entry_ids=[entry_id],
                    expected_roles={entry_id: "published"},
                    forbidden_entry_ids=[candidate_id],
                    filters={"scope": scope},
                    expects_pending_warning=True,
                )
        elif role == "pending_candidate":
            add(
                split,
                "pending_candidate",
                text=phrase,
                mode="immediate",
                answerable=True,
                expected_entry_ids=[entry_id],
                expected_roles={entry_id: "candidate"},
                filters={"scope": scope},
            )
            add(
                split,
                "verified_excludes_candidate",
                text=phrase,
                mode="verified",
                answerable=False,
                forbidden_entry_ids=[entry_id],
                filters={"scope": scope},
            )
        elif role == "expired_entry":
            add(
                split,
                "expired_entry",
                text=identifier,
                mode="immediate",
                answerable=False,
                forbidden_entry_ids=[entry_id],
            )
        elif role == "distractor":
            add(
                split,
                "phrase",
                text=phrase,
                mode="verified",
                answerable=True,
                expected_entry_ids=[entry_id],
                expected_roles={entry_id: "published"},
            )

    # Unanswerable queries are synthetic and have no matching entry. They are
    # generated deterministically for each split.
    for split in QUERY_SPLITS:
        rng = random.Random(seed ^ (0xBAD5EED if split == SPLIT_HELD_OUT else 0x5EEDBAD))
        wanted = max(64, min(400, count // 10))
        for _ in range(wanted):
            token_a = f"zzqx{rng.randrange(10**9):09d}"
            token_b = f"frobnicate{rng.randrange(10**9):09d}"
            add(
                split,
                "unanswerable",
                text=f"{token_a} {token_b}",
                mode="immediate",
                answerable=False,
            )
    return pools


def _allocate_counts(pool_sizes: dict[str, int], total: int) -> dict[str, int]:
    """Allocate a deterministic per-category query count honouring pool sizes."""
    weights = _category_weights()
    desired: dict[str, int] = {}
    for category, weight in weights.items():
        desired[category] = min(pool_sizes[category], max(1, round(weight * total)))
    # Trim if the minimums overshoot the requested total.
    while sum(desired.values()) > total:
        candidates = [
            (desired[category] > 1 and pool_sizes[category] > 0, desired[category], category)
            for category in desired
        ]
        candidates.sort(key=lambda item: (-item[1], item[2]))
        reduced = False
        for allowed, value, category in candidates:
            if allowed and value > 1:
                desired[category] -= 1
                reduced = True
                break
        if not reduced:
            break
    # Fill remaining capacity deterministically up to the target total.
    while sum(desired.values()) < total:
        progressed = False
        for category in sorted(desired):
            if desired[category] < pool_sizes[category]:
                desired[category] += 1
                progressed = True
                if sum(desired.values()) >= total:
                    break
        if not progressed:
            break
    return desired


def build_tier_queries(
    count: int,
    seed: int,
    targets: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return deterministic labelled queries split into tuning and held-out.

    Each split receives at least 240 held-out queries (or the full available
    pool for the smallest tier) and the two splits use disjoint query families
    and disjoint target entries. Unanswerable queries carry
    ``answerable: false`` and an empty expected set.
    """
    if targets is None:
        targets = []
        for _ in iter_tier_entries(count, seed, targets=targets):
            pass
    pools = _build_query_pools(targets, count, seed)
    desired_total = {
        SPLIT_HELD_OUT: max(240, min(2_000, count // 10)),
        SPLIT_TUNING: max(120, max(240, min(2_000, count // 10)) // 2),
    }
    queries: list[dict[str, Any]] = []
    for split in QUERY_SPLITS:
        split_pools = pools[split]
        allocation = _allocate_counts(
            {category: len(items) for category, items in split_pools.items()},
            desired_total[split],
        )
        selected: list[dict[str, Any]] = []
        for category in sorted(allocation):
            selected.extend(split_pools[category][: allocation[category]])
        # Deterministic interleave without relying on set iteration order.
        selected.sort(key=lambda query: (query["category"], query["query"], query["expected_entry_ids"]))
        key = _split_key(split)
        for seq, query in enumerate(selected, start=1):
            query = dict(query)
            query["id"] = f"q{count}-{key}-{seq:05d}"
            queries.append(query)
    queries.sort(key=lambda query: query["id"])
    return queries


def tier_metadata(
    count: int,
    seed: int,
    targets: list[dict[str, Any]],
    queries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Summarize a tier corpus and its labelled query manifest."""
    split_counts = {
        split: {
            "total": sum(1 for query in queries if query["split"] == split),
            "answerable": sum(1 for query in queries if query["split"] == split and query["answerable"]),
            "unanswerable": sum(
                1 for query in queries if query["split"] == split and not query["answerable"]
            ),
        }
        for split in QUERY_SPLITS
    }
    categories = sorted({str(query["category"]) for query in queries})
    families_by_split = {
        split: sorted({str(query["family"]) for query in queries if query["split"] == split})
        for split in QUERY_SPLITS
    }
    targets_by_split = {
        split: sum(1 for target in targets if target["split"] == split) for split in QUERY_SPLITS
    }
    # Direct-ID cases use held-out targets in readable namespaces.
    readable_namespaces = {"shared", "project-atlas", "project-borealis"}
    direct_cases: list[str] = []
    for target in targets:
        if target["split"] != SPLIT_HELD_OUT:
            continue
        if target["namespace"] not in readable_namespaces:
            continue
        if target["role"] in {"identifier", "pending_candidate", "correction_candidate"}:
            direct_cases.append(str(target["entry_id"]))
        if len(direct_cases) >= 12:
            break
    if not direct_cases:
        for target in targets:
            if target["namespace"] in readable_namespaces:
                direct_cases.append(str(target["entry_id"]))
            if len(direct_cases) >= 12:
                break
    manifest_core = json.dumps(queries, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {
        "tier": count,
        "seed": seed,
        "entries": count,
        "reference_now": _iso(REFERENCE_NOW),
        "query_total": len(queries),
        "query_splits": split_counts,
        "categories": categories,
        "unanswerable_categories": list(UNANSWERABLE_CATEGORIES),
        "families_by_split": families_by_split,
        "targets_by_split": targets_by_split,
        "held_out_labelled_queries": split_counts[SPLIT_HELD_OUT]["total"],
        "direct_id_cases": direct_cases,
        "changes_feed_probe_prefix": f"vis-{count}-{seed}",
        "queries_sha256": hashlib.sha256(manifest_core).hexdigest(),
        "split_policy": (
            "Tuning and held-out queries use disjoint family names and disjoint target "
            "entries (alternating ten-entry cycles); held-out labels are never used for tuning."
        ),
    }


def generate_tier_corpus(count: int, seed: int) -> dict[str, Any]:
    """Return a complete tier corpus with entries, labelled queries, and metadata."""
    if count not in TIER_SIZES:
        raise ValueError(f"count must be one of {TIER_SIZES}")
    targets: list[dict[str, Any]] = []
    entries = list(iter_tier_entries(count, seed, targets=targets))
    queries = build_tier_queries(count, seed, targets)
    metadata = tier_metadata(count, seed, targets, queries)
    return {"metadata": metadata, "entries": entries, "queries": queries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=10_000, help="number of entries (default 10000)")
    parser.add_argument(
        "--tier",
        type=int,
        choices=TIER_SIZES,
        default=None,
        help="emit a deterministic acceptance tier (1600, 10000, or 100000) instead of legacy rows",
    )
    parser.add_argument("--seed", type=int, default=7, help="deterministic seed (default 7)")
    parser.add_argument("--out", required=True, type=Path, help="output JSONL file")
    parser.add_argument(
        "--queries-out",
        type=Path,
        default=None,
        help="with --tier, write the labelled query manifest JSON",
    )
    args = parser.parse_args(argv)

    if args.tier is not None:
        targets: list[dict[str, Any]] = []
        args.out.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with args.out.open("w", encoding="utf-8", newline="\n") as handle:
            for entry in iter_tier_entries(args.tier, args.seed, targets=targets):
                handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
                written += 1
        queries = build_tier_queries(args.tier, args.seed, targets)
        metadata = tier_metadata(args.tier, args.seed, targets, queries)
        if args.queries_out is not None:
            args.queries_out.parent.mkdir(parents=True, exist_ok=True)
            with args.queries_out.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    {"metadata": metadata, "queries": queries},
                    handle,
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                handle.write("\n")
        print(
            f"wrote {written} tier-{args.tier} entries (seed={args.seed}) to {args.out}; "
            f"queries={len(queries)} held_out={metadata['held_out_labelled_queries']}"
        )
        return 0

    if args.entries < 1:
        parser.error("--entries must be positive")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8", newline="\n") as handle:
        for entry in generate_entries(args.entries, args.seed):
            handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"wrote {args.entries} entries (seed={args.seed}) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
