<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Mentor operation

The mentor is an external AI session the operator starts manually. The gateway
does not launch, bill, or manage a model. It provides a normal bridge connection
plus a time-limited review role that the operator grants. Without a mentor, all
normal read, capture, and search work continues; reviews simply stay queued.

## Starting a mentor

1. Start the operator's chosen AI session on any machine that can reach the
   gateway, using the same `knowlageMCP-mcp` bridge (host/port configured as in
   the agent setup) and the mentor skill.
2. The canonical mentor skill ships as
   `src/knowlage_mcp/resources/mentor.md`. The development copy is
   `skills/knowlageMCP/mentor.md`, kept byte-identical by
   `python scripts/sync_skills.py`. The bridge also exposes it as the MCP
   resource `knowlageMCP://mentor`. `get_protocol_info` reports `mentor_uri`
   and the SHA-256 `mentor_digest` over the exact packaged bytes.
3. In that session, have the mentor call `register_agent` and then
   `request_mentor` with the namespace and scopes it needs.
4. The response contains a request ID and a short human comparison code.

If the bridge reports a skill digest discrepancy against the gateway, upgrade
and restart the bridge before reviewing. A gateway upgrade alone does not
replace the client's locally served skill text.

## Approving on the host

```bash
knowlageMCP-gatewayctl enrollments
knowlageMCP-gatewayctl approve REQUEST --role mentor --ttl 2h --namespace shared
```

`REQUEST` is the request ID. The short comparison code shown in `enrollments`
is for operator verification only: it lets you confirm that the row you are
about to approve is the one the agent reported. It is not an approval
credential; `approve` always takes the request ID. `watch` streams new
requests live, which is the comfortable way to operate this step.

Approval rules:

- The approval binds to the exact pending client session and the requested
  scopes. It never binds to a display name or an agent label.
- A request expires after `mentor_request_lifetime` (default 10 minutes).
  Expired requests cannot be approved; the agent must request again.
- Mentor rights apply only to calls made after the approval, last for the
  given TTL (default 2 hours from `mentor_approved_lifetime`), and are
  revocable at any time with `knowlageMCP-gatewayctl revoke SESSION`.
- In hardened mode, the session must carry a verified trusted-transport
  principal and the gateway stores only a non-reversible principal digest.

## Scopes and capability routing

Scopes are the namespaces and review areas the mentor may touch. Grant the
narrowest scopes the task needs, usually one shared namespace. A short TTL is
the norm: a few hours of review work, then revoke or let it expire. Re-approval
is a fresh decision, not an extension.

Capability routing is enabled by default (`review.capability_routing = true`);
set it to `false` to disable routing. The queue soft-deprioritizes jobs whose
required capabilities do not match scopes declared at approval. Required
capabilities come from `requires:*` tags and backend, compiler, or host scope
values. Declared capabilities use the current approved scopes such as
`capability:cuda` or `requires:gcc-15`; an unqualified declaration such as
`capability:cuda` matches both `requires:cuda` tags and a `backend:cuda` scope.
Declared capabilities are honored only while the mentor grant is live, and a
narrowed re-approval replaces earlier scopes. Routing is soft, so a lone
eligible mentor can still lease an unmatched item and repeated same-filter
`review_next` calls renew that lease in place. Submit `inconclusive` with the
missing capability instead of pretending to verify it.

## Lease etiquette and priority

- `review_next` returns one leased item at a time with a lease
  (`review.lease_seconds`, default 600 s). Take one item, do the work, submit,
  and take the next.
- Calling `review_next` again with the same filters for a live lease renews
  that lease. If the request no longer matches the held item through tags,
  kind, scope, namespace, or capability routing, the old lease is requeued and
  another matching item is selected; a session never holds two leases at once.
- A lapsed lease reopens the job without consuming an attempt. Any eligible
  reviewer can then claim it, and a reconnecting reviewer requesting another
  category advances to a matching job.
- Priority tiers run in this order: credible contradictions or harmful feedback
  (`misleading`/`contradicted`), durable user corrections
  (`agent_reported_user` plus instruction or preference), frequently used weak
  claims, expensive reproducible findings (importance 4 to 5), stale claims
  due for `review_after`, consolidation lineage, then ordinary items. Age is
  the tie-break.
- One lease in every `review.starvation_every` (default 10) goes to the oldest
  waiting eligible item so low-priority work does not starve.
- A lease that expires across a restart re-opens the item. It is not marked
  successful and does not count against the mentor.
- The per-session budget is `review.mentor_items_per_session` (default 20).
  It bounds the number of distinct items a session may lease; renewing an
  existing lease does not consume it, including a matching or soft-fallback
  held lease at the cap. A non-matching held lease is requeued before the
  budget is applied, after which `review_next` reports the queue empty for that
  session when no new item fits. Set it to `0` to disable the cap.
- If reproduction or the needed environment is unavailable, submit
  `inconclusive` or let the lease lapse. An `inconclusive` submission requeues
  the item and consumes one of its `review.max_attempts` attempts. At the limit
  the job becomes `exhausted` and remains visible to the operator. An audited
  requeue resets attempts:

```bash
knowlageMCP-gatewayctl review requeue JOB --reason "new evidence available"
```

## Evidence requirements

A `submit_review` needs, for the exact leased revision:

- `result`: `supports`, `contradicts`, `inconclusive`, `duplicate`, or
  `out_of_scope`;
- `method`: how the check was done (for example a test command or a source
  reference);
- `evidence`: the observed result, short and bounded;
- optionally `conditions` and `limitations`.

Evidence class rules:

- `supports` with source inspection supports `source_checked`.
- `supports` with an independent reproduction under matching conditions may
  support `reproduced`. The conditions and environment must be included.
- Copied reports, checksum equality, task success, and repeated model agreement
  never justify a higher class. Same-family copied evidence for `reproduced` is
  rejected.
- Mentors never assign `operator_confirmed`; an attempt is rejected and the
  lease returns without consuming an attempt.
- `contradicts` requires credible contrary evidence under compatible
  conditions. An environment mismatch (different compiler, backend, or host)
  cannot disprove the original claim. A compatible contradiction preserves
  both sides, records a `contradicts` edge, and marks the reviewed revision
  disputed without erasing the published base.
- `duplicate` identifies the canonical revision and links it, preserving
  independent evidence and distinctions. `out_of_scope` explains the mismatch
  and archives the rejected pending proposal.
- `inconclusive` records what is missing and consumes an attempt.

`supports` or `contradicts` on an eligible revision is what can move the
lifecycle. Publication uses compare-and-swap on the entry's current pointer: a
competing approval that lost the race stays a reviewable conflict and never
overwrites a newer accepted revision. Check the returned lifecycle and evidence
class before saying published. Peer votes alone never publish.

## Consolidation

Use `review_consolidate` only when the gateway advertises the
`review_consolidation` feature and the session holds mentor authority for the
namespace:

- Operations: `summarize`, `duplicate`, `correction`, `specialization`,
  `generalization`.
- Supply exact readable `source_revision_ids` from one namespace, a scope, and
  a short rationale. For `summarize`, optional proposed summary lines become
  draft lines; every statement must link to exact sources. Missing sources,
  stale evidence, and disputed claims block a confident summary.
- A rewrite creates a candidate revision or draft for another eligible
  reviewer. The mentor never publishes its own synthesis.
- Cross-namespace sources, topic parent cycles, and self-authored consolidation
  are rejected. A narrower replacement is a new candidate, not an overwrite.
- On older hosts, use `propose_revision` with explicit lineage when supported,
  or report the recommendation.

## Topics and summaries

Topic summaries accelerate recall without replacing direct matches.
Namespace-local slugs and aliases resolve within one namespace; a claim can
belong to several topics. Suggested paths include `project/alpaka/simd`,
`technology/cuda`, `infrastructure/hal`, and `project/computeMCP`.

`get_topic` serves only ready statements from the current generation whose
source revisions are still readable, published, unexpired, non-forgotten, and
non-disputed. A read rechecks every source even while a rebuild is pending.
On amendment, dispute, expiry, access change, supersession, or forget, stale
lines block at read time and the rebuild is invalidated. Operators can request
a rebuild with:

```bash
knowlageMCP-gatewayctl topic rebuild TOPIC --namespace NS
```

The rebuild uses compare-and-swap on generation, so a delayed worker cannot
publish stale lines. Directly matching fresh candidates still appear when a
summary exists.

## No self-approval

A mentor may not independently approve a revision it authored or modified, nor
one to which it contributed. Eligibility is re-checked at submission, including
the author/contributor family restriction. A mentor-generated rewrite becomes
a candidate revision for a different eligible reviewer or the operator.
Operator overrides are explicit and auditable, and are not presented as
independent review.

## Feedback and utility

Agents record one effective usefulness vote per task family and revision with
`record_feedback` (`essential`, `helpful`, `irrelevant`, `misleading`,
`outdated`, `contradicted`). The review queue treats `misleading` and
`contradicted` as harmful priority signals. Estimated time saved is stored but
never changes ranking or utility. Repeated votes from the same root family
never add confidence.

## Budget

- One lease at a time; 20 items per session by default; 2 hour TTL by default.
- The gateway does not pay for tokens. The operator's model budget is an
  external constraint the operator manages.

## Revocation

```bash
knowlageMCP-gatewayctl revoke SESSION
```

Revocation stops review eligibility immediately. Completed reviews survive
revocation and mentor expiry.

## What happens without a mentor

- Agents record candidates, capture checkpoints, search, correct, and report
  outcomes normally. Candidates are immediately discoverable with unverified
  labels.
- Reviews accumulate in the queue with priority tiers and starvation
  reservation.
- The operator can always publish, retract, or forget directly via
  `gatewayctl memory` commands; review requeue is a separate audited recovery
  action, and that operator path is not independent review.
