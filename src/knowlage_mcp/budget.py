# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Byte and token budgeting for compact responses.

Every budget decision is made against the exact UTF-8 JSON that the MCP
application envelope will carry: sorted keys, compact separators, unescaped
Unicode, and the ``{"ok": true, "data": ...}`` wrapper. The token number is a
byte-derived estimate (``ceil(bytes / 4)``), never a tokenizer call, and the
method label travels with every response.
"""

from __future__ import annotations

import json
from typing import Any, TypeVar

from pydantic import BaseModel

from .models import TOKEN_ESTIMATE_METHOD

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def compact_json(value: Any) -> str:
    """Serialize ``value`` exactly as the MCP envelope serializer does."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compact_json_bytes(value: Any) -> bytes:
    return compact_json(value).encode("utf-8")


def envelope_bytes(data: dict[str, Any]) -> int:
    """Return the UTF-8 byte length of the success envelope around ``data``."""
    return len(compact_json_bytes({"ok": True, "data": data}))


def estimate_tokens(byte_length: int) -> int:
    """Return the documented soft token estimate for a serialized byte length."""
    return (max(0, byte_length) + 3) // 4


def settle_response(model: _ModelT) -> tuple[_ModelT, int, int]:
    """Fix ``approx_bytes`` and ``estimated_tokens`` to the serialized payload.

    Adding the two numeric fields changes the serialized length, so the values
    are iterated to a fixed point. A short cycle (digit-width boundary) stops
    deterministically on the last stable sample.
    """
    estimated = int(getattr(model, "estimated_tokens", 0) or 0)
    approx = int(getattr(model, "approx_bytes", 0) or 0)
    updates: dict[str, Any] = {}
    if hasattr(model, "estimated_tokens"):
        updates["estimated_tokens"] = estimated
    if hasattr(model, "approx_bytes"):
        updates["approx_bytes"] = approx
    candidate = model.model_copy(update=updates) if updates else model
    seen: set[tuple[int, int]] = set()
    data_len = 0
    for _ in range(10):
        payload = candidate.model_dump(mode="json")
        data_len = len(compact_json_bytes(payload))
        next_estimated = estimate_tokens(data_len)
        next_approx = data_len
        if next_estimated == estimated and (next_approx == approx or not hasattr(model, "approx_bytes")):
            return candidate, data_len, next_estimated
        state = (next_estimated, next_approx)
        if state in seen:
            # Oscillation at a digit boundary: accept the current serialization
            # and recompute the estimate for the payload that will be sent.
            final_payload = candidate.model_dump(mode="json")
            final_len = len(compact_json_bytes(final_payload))
            final_est = estimate_tokens(final_len)
            final_updates: dict[str, Any] = {}
            if hasattr(model, "estimated_tokens"):
                final_updates["estimated_tokens"] = final_est
            if hasattr(model, "approx_bytes"):
                final_updates["approx_bytes"] = final_len
            return model.model_copy(update=final_updates), final_len, final_est
        seen.add(state)
        estimated = next_estimated
        approx = next_approx
        updates = {}
        if hasattr(model, "estimated_tokens"):
            updates["estimated_tokens"] = estimated
        if hasattr(model, "approx_bytes"):
            updates["approx_bytes"] = approx
        candidate = model.model_copy(update=updates)
    final_payload = candidate.model_dump(mode="json")
    final_len = len(compact_json_bytes(final_payload))
    return candidate, final_len, estimate_tokens(final_len)


def fits_envelope(model: BaseModel, max_bytes: int) -> bool:
    """Return whether the settled model fits inside the success envelope."""
    settled, _data_len, _estimate = settle_response(model)
    return envelope_bytes(settled.model_dump(mode="json")) <= max_bytes


def serialize_with_budget(
    model: _ModelT,
    max_bytes: int,
    *,
    token_method: str = TOKEN_ESTIMATE_METHOD,
) -> tuple[dict[str, Any], int, bool]:
    """Serialize ``model`` and report ``(payload, approx_bytes, fits)``.

    The shared helper is used by compact search/context, topics, feed and
    detail callers so all of them measure the same final envelope.
    """
    del token_method  # the method label is carried by the model itself
    settled, data_len, _estimate = settle_response(model)
    payload = settled.model_dump(mode="json")
    return payload, data_len, envelope_bytes(payload) <= max_bytes


def fit_topic_view(payload: dict[str, Any], max_bytes: int) -> tuple[dict[str, Any], int, bool]:
    """Trim a topic view mapping to the byte budget and report truncation.

    The input is a serialized topic mapping. When it exceeds the budget,
    trailing statements are dropped first, then optional warnings are shortened
    until the envelope fits or no statements remain.
    """
    data = dict(payload)
    data.setdefault("estimated_tokens", 0)
    data.setdefault("approx_bytes", 0)
    data.setdefault("token_estimate_method", TOKEN_ESTIMATE_METHOD)

    def settle(data_map: dict[str, Any]) -> tuple[dict[str, Any], int]:
        current = dict(data_map)
        estimated = int(current.get("estimated_tokens", 0) or 0)
        for _ in range(8):
            current["estimated_tokens"] = estimated
            size = len(compact_json_bytes(current))
            next_value = estimate_tokens(size)
            if next_value == estimated:
                current["approx_bytes"] = size
                # Recompute once more with approx_bytes fixed.
                size = len(compact_json_bytes(current))
                current["estimated_tokens"] = estimate_tokens(size)
                current["approx_bytes"] = len(compact_json_bytes(current))
                return current, len(compact_json_bytes(current))
            estimated = next_value
        current["approx_bytes"] = len(compact_json_bytes(current))
        return current, len(compact_json_bytes(current))

    settled, size = settle(data)
    if envelope_bytes(settled) <= max_bytes:
        return settled, size, False
    statements = settled.get("statements")
    truncated = False
    if isinstance(statements, list):
        while statements:
            statements = list(statements[:-1])
            truncated = True
            candidate = dict(settled)
            candidate["statements"] = statements
            candidate["truncated"] = True
            settled, size = settle(candidate)
            if envelope_bytes(settled) <= max_bytes:
                return settled, size, True
    # No statements left; trim warnings list one at a time if present.
    warnings = settled.get("warnings")
    if isinstance(warnings, list):
        while warnings:
            warnings = list(warnings[:-1])
            candidate = dict(settled)
            candidate["warnings"] = warnings
            settled, size = settle(candidate)
            if envelope_bytes(settled) <= max_bytes:
                return settled, size, truncated
    return settled, size, truncated


__all__ = [
    "TOKEN_ESTIMATE_METHOD",
    "compact_json",
    "compact_json_bytes",
    "envelope_bytes",
    "estimate_tokens",
    "fit_topic_view",
    "fits_envelope",
    "serialize_with_budget",
    "settle_response",
]
