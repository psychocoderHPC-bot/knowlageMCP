#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Keep generated development skill copies byte-identical to packaged resources.

The packaged files under ``src/knowlage_mcp/resources/`` are canonical. This
script copies them to ``skills/knowlageMCP/`` or, with ``--check``, verifies
exact UTF-8 bytes and SHA-256 digests without modifying files.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

RESOURCE_ROOT = Path("src/knowlage_mcp/resources")
SKILL_ROOT = Path("skills/knowlageMCP")
SKILL_NAMES: tuple[str, ...] = ("SKILL.md", "mentor.md")


@dataclass(frozen=True)
class SkillFile:
    """One verified canonical resource and its generated development copy."""

    name: str
    digest: str
    canonical: Path
    distributed: Path


class SkillSyncError(RuntimeError):
    """Raised when a canonical resource or generated copy cannot be verified."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_canonical(path: Path) -> bytes:
    if not path.is_file():
        raise SkillSyncError(f"missing canonical skill resource: {path}")
    data = path.read_bytes()
    if not data:
        raise SkillSyncError(f"canonical skill resource is empty: {path}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SkillSyncError(f"canonical skill resource is not valid UTF-8: {path}") from exc
    if not data.endswith(b"\n"):
        raise SkillSyncError(f"canonical skill resource must end with a final newline: {path}")
    return data


def inspect(root: Path) -> tuple[list[SkillFile], list[str]]:
    """Return verified files and a list of exact-byte or digest problems."""
    files: list[SkillFile] = []
    problems: list[str] = []
    for name in SKILL_NAMES:
        canonical = root / RESOURCE_ROOT / name
        distributed = root / SKILL_ROOT / name
        try:
            canonical_bytes = _validate_canonical(canonical)
        except SkillSyncError as exc:
            problems.append(str(exc))
            continue
        canonical_digest = sha256_hex(canonical_bytes)
        if not distributed.is_file():
            problems.append(
                f"missing generated skill copy: {distributed} (expected sha256={canonical_digest})"
            )
            continue
        distributed_bytes = distributed.read_bytes()
        distributed_digest = sha256_hex(distributed_bytes)
        if distributed_bytes != canonical_bytes:
            problems.append(
                f"{name} differs: canonical sha256={canonical_digest}, generated sha256={distributed_digest}"
            )
            continue
        if distributed_digest != canonical_digest:
            problems.append(f"{name} digest mismatch: {distributed_digest} != {canonical_digest}")
            continue
        files.append(
            SkillFile(
                name=name,
                digest=canonical_digest,
                canonical=canonical,
                distributed=distributed,
            )
        )
    return files, problems


def sync(root: Path) -> list[SkillFile]:
    """Write generated development copies from the canonical packaged resources."""
    for name in SKILL_NAMES:
        canonical = root / RESOURCE_ROOT / name
        distributed = root / SKILL_ROOT / name
        canonical_bytes = _validate_canonical(canonical)
        if not distributed.is_file() or distributed.read_bytes() != canonical_bytes:
            distributed.parent.mkdir(parents=True, exist_ok=True)
            distributed.write_bytes(canonical_bytes)
    files, problems = inspect(root)
    if problems:
        raise SkillSyncError("; ".join(problems))
    return files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync or verify knowlageMCP skill copies.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify exact UTF-8 bytes and SHA-256 digests without writing files",
    )
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    try:
        if args.check:
            files, problems = inspect(root)
            if problems:
                for problem in problems:
                    print(f"error: {problem}", file=sys.stderr)
                return 1
            for item in files:
                print(f"ok {item.name} sha256={item.digest}")
            return 0
        files = sync(root)
        for item in files:
            print(f"synced {item.distributed.relative_to(root)} sha256={item.digest}")
        return 0
    except SkillSyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
