# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
"""Compatibility module exporting the v2 JSONL transfer helpers.

The canonical implementation lives in :mod:`knowlage_mcp.transfer`; this
module keeps the historical ``export`` import path available for operator
scripts and service wiring.
"""

from __future__ import annotations

from .transfer import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_RECORDS,
    SCHEMA_VERSION,
    TransferManager,
    export_jsonl_v2,
    import_jsonl_v2,
)

__all__ = [
    "MAX_IMPORT_BYTES",
    "MAX_IMPORT_RECORDS",
    "SCHEMA_VERSION",
    "TransferManager",
    "export_jsonl_v2",
    "import_jsonl_v2",
]
