# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Fixtures for the spec-v2 acceptance suite."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from acceptance_support import AcceptanceEnv, build_acceptance_env


@pytest.fixture(params=["lexical", "hybrid_fake", "hybrid_unavailable"])
def acceptance_env(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[AcceptanceEnv]:
    env = build_acceptance_env(tmp_path, lane=str(request.param))
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def lexical_env(tmp_path: Path) -> Iterator[AcceptanceEnv]:
    env = build_acceptance_env(tmp_path, lane="lexical")
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def hybrid_env(tmp_path: Path) -> Iterator[AcceptanceEnv]:
    env = build_acceptance_env(tmp_path, lane="hybrid_fake")
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]
