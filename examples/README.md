# SPDX-FileCopyrightText: 2026 René Widera
# SPDX-License-Identifier: ISC
#
# Illustrative examples.

# Examples

Everything in this directory is an **illustration** of the documented protocol,
not a dependency or a supported product surface. All data is synthetic.

## openapi_client.py

A dependency-light walkthrough of the raw HTTP handshake (standard library
only) against a locally running gateway:

1. `GET /v1/health` (no auth).
2. `POST /v1/bridge/register` (no auth) returns a session token and actor
   handle. The token is a secret and stays in the client process.
3. `POST /v1/tools/search` with `Authorization: Bearer <token>` and the actor
   handle makes one bounded tool call.
4. `POST /v1/bridge/close` releases the session.

Run it with a local gateway up:

```bash
python examples/openapi_client.py                # default http://127.0.0.1:2230
python examples/openapi_client.py http://127.0.0.1:9999   # custom port
```

For normal agent use you do not write this handshake yourself: the
`knowlageMCP-mcp` stdio bridge performs registration internally and keeps the
token out of model-visible tool results. This example exists to show what the
bridge does under the hood and to give a minimal, auditable reference for the
HTTP contract documented in [docs/protocol.md](../docs/protocol.md).

## Memory v2 discovery and calls

Legacy clients keep the original handshake. An upgraded client first reads the
public discovery document:

```bash
curl -sS http://127.0.0.1:2230/v1/protocol
```

Check `capabilities` for `memory_v2`, read `limits`, and compare `skill_digest`
and `mentor_digest` with the installed bridge and worker skills. Then use the
same bearer flow to call `get_context` with `mode: "immediate"`,
`format: "compact"`, and `max_bytes`, call `search_compact`,
`capture_checkpoint`, `changes_since` with the returned watermark, and
`get_entry` with both IDs. The single dispatcher at `POST /v1/tools/{tool}`
validates the same typed arguments as the MCP transports and returns the same
envelopes. See [docs/protocol.md](../docs/protocol.md) and
[docs/skills.md](../docs/skills.md) for the full surface and legacy fallback.
