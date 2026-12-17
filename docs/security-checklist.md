<!--
SPDX-FileCopyrightText: 2026 René Widera
SPDX-License-Identifier: ISC
-->

# Security checklist

This checklist maps the trust-model claims in `SECURITY.md` to the code that
enforces each guarantee and the regression test that pins it. "Enforcement" is
the production code path that rejects a violating request; "Regression test" is
the test that fails if that enforcement is removed or weakened.

Run the whole set with `scripts/check.sh`. Each row lists the test module and
the test functions that exercise that guarantee.

## 1. Admin surface

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Admin socket is created with mode 0600 | `src/knowlage_mcp/admin.py` `AdminServer.start` | `tests/integration/test_admin.py::test_admin_socket_permissions_and_status` |
| Admin socket rejects a peer whose uid differs from the service owner | `src/knowlage_mcp/admin.py` `peer_uid`, `peer_uid_allowed` | `tests/integration/test_admin.py::test_peer_uid_check_when_available` |
| Admin socket refuses a symlinked or pre-existing regular-file path | `src/knowlage_mcp/admin.py` `AdminServer.start` | `tests/security/test_transport_security.py::test_admin_socket_refuses_symlink_live_socket_and_regular_file` |
| A second server cannot bind the same admin socket | `src/knowlage_mcp/admin.py` `AdminServer.start` | `tests/integration/test_admin.py::test_second_server_on_same_socket_is_refused` |
| Admin paths and commands are not reachable over the agent TCP surface | `src/knowlage_mcp/gateway.py` (no admin routes) | `tests/security/test_agent_boundaries.py::test_admin_paths_and_commands_are_not_served_over_tcp` |

## 2. Identity and sessions

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Registration ignores or rejects forged `agent_id`/`session_id`/`root_agent_id` | `src/knowlage_mcp/identity.py` `register` | `tests/security/test_identity_forgery.py::test_http_registration_ignores_or_rejects_forged_ids`, `tests/security/test_identity_forgery.py::test_mcp_register_agent_does_not_accept_forged_ids` |
| Child registration cannot choose its own root | `src/knowlage_mcp/identity.py` `register` | `tests/security/test_identity_forgery.py::test_child_registration_cannot_choose_root` |
| Tool schemas reject forged identity fields in arguments | `src/knowlage_mcp/gateway.py` tool argument validation | `tests/security/test_identity_forgery.py::test_tool_schema_rejects_forged_identity_fields` |
| An actor handle from another session is rejected | `src/knowlage_mcp/identity.py` `authenticate` | `tests/security/test_identity_forgery.py::test_actor_handle_of_another_session_is_rejected` |
| A multiplexed bridge with no actor fails closed | `src/knowlage_mcp/bridge.py` | `tests/security/test_identity_forgery.py::test_multiplexed_bridge_without_actor_fails_closed` |
| Role fields in payloads cannot self-grant authority | `src/knowlage_mcp/identity.py` `approve_mentor` | `tests/security/test_mentor_and_review.py::test_role_fields_in_payloads_cannot_self_grant` |
| Revoking a parent cascades to descendants | `src/knowlage_mcp/identity.py` `revoke` | `tests/unit/test_identity.py::test_revoking_parent_cascades_to_descendants` |
| Idle and absolute session expiry are enforced | `src/knowlage_mcp/identity.py` `authenticate` | `tests/unit/test_identity.py::test_idle_and_absolute_session_expiry`, `tests/security/test_sessions.py::test_idle_timeout_expires_a_session`, `tests/security/test_sessions.py::test_absolute_lifetime_expires_a_session` |
| Session close and revoke are not replayable | `src/knowlage_mcp/identity.py` `close_session`, `revoke` | `tests/security/test_sessions.py::test_session_close_replay_is_rejected`, `tests/security/test_sessions.py::test_gatewayctl_revoke_replay_is_rejected` |
| Bootstrap revokes live sessions and is idempotent | `src/knowlage_mcp/identity.py` `bootstrap` | `tests/unit/test_identity.py::test_bootstrap_is_idempotent_and_revokes_live_sessions` |

## 3. Namespace ACLs and retrieval

| Guarantee | Enforcement | Regression test |
|---|---|---|
| The personal namespace is not readable without a privileged explicit grant | `src/knowlage_mcp/policy.py` `readable_namespaces`, `require_read` | `tests/unit/test_policy.py::test_personal_namespace_requires_privileged_explicit_grant`, `tests/unit/test_retrieval.py::test_personal_namespace_is_not_readable_without_privilege` |
| A shared-only agent sees no foreign content | `src/knowlage_mcp/retrieval.py` search ACL filter | `tests/security/test_namespace_isolation.py::test_shared_only_agent_sees_no_foreign_content` |
| A semantic hit payload namespace is not trusted for ACL; it is re-checked | `src/knowlage_mcp/retrieval.py` hybrid merge | `tests/unit/test_semantic_retrieval.py::test_payload_namespace_is_not_trusted_for_acl` |
| Archived and superseded hits are dropped from results | `src/knowlage_mcp/retrieval.py` lifecycle filter | `tests/unit/test_semantic_retrieval.py::test_archived_and_superseded_hits_are_dropped` |
| Candidates are labelled low-trust and can be excluded | `src/knowlage_mcp/retrieval.py` candidate filter | `tests/unit/test_retrieval.py::test_candidates_are_labelled_low_trust`, `tests/unit/test_semantic_retrieval.py::test_candidate_is_low_trust_and_excluded_when_configured` |
| A reranker reorders but cannot add an entry | `src/knowlage_mcp/retrieval.py` rerank | `tests/unit/test_semantic_retrieval.py::test_reranker_reorders_but_cannot_add_an_entry` |
| Retract excludes an entry from retrieval immediately | `src/knowlage_mcp/knowledge.py` `memory_retract` | `tests/unit/test_knowledge.py::test_retract_excludes_entry_immediately` |

## 4. Evidence

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Traversal and absolute evidence IDs are rejected | `src/knowlage_mcp/evidence.py` `EvidenceStore.get` | `tests/security/test_evidence_paths.py::test_traversal_and_absolute_evidence_ids_are_rejected` |
| A symlink inside the evidence root is rejected | `src/knowlage_mcp/evidence.py` `EvidenceStore.get` | `tests/security/test_evidence_paths.py::test_symlink_inside_evidence_root_is_rejected` |
| Uploaded text is redacted for credential patterns | `src/knowlage_mcp/evidence.py` `redact_text`, `scan_for_secrets` | `tests/unit/test_evidence.py::test_secret_redaction_on_put`, `tests/unit/test_evidence.py::test_redact_text_is_idempotent` |
| Evidence size and quota are enforced | `src/knowlage_mcp/evidence.py` `EvidenceStore.put` | `tests/unit/test_evidence.py::test_size_cap`, `tests/unit/test_evidence.py::test_quota_enforced` |
| Unreferenced evidence deletion respects the deletion ledger | `src/knowlage_mcp/evidence.py` `EvidenceStore.delete_unreferenced` | `tests/unit/test_evidence.py::test_delete_unreferenced_respects_ledger` |
| Evidence uses its own byte budget, not the generic JSON limit | `src/knowlage_mcp/gateway.py` evidence route | `tests/security/test_transport_security.py::test_evidence_uses_its_own_byte_budget`, `tests/integration/test_gateway_http.py::test_evidence_cap_is_object_limit_not_generic_json_limit` |

## 5. Secrets

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Only the SHA-256 hash of a session token is stored | `src/knowlage_mcp/identity.py` `register`, `authenticate` | `tests/security/test_secrets.py::test_tokens_never_appear_in_observable_outputs` |
| Tokens never appear in observable HTTP or MCP output | `src/knowlage_mcp/gateway.py`, `src/knowlage_mcp/bridge.py` | `tests/security/test_secrets.py::test_tokens_never_appear_in_observable_outputs`, `tests/integration/test_gateway_http.py::test_health_reveals_no_secrets` |
| API key values are never stored in config | `src/knowlage_mcp/config.py` `redact` | `tests/unit/test_config.py::test_api_key_values_are_never_stored`, `tests/unit/test_config.py::test_redaction_hides_url_credentials_and_keeps_env_names` |
| Config redaction masks credential keys | `src/knowlage_mcp/config.py` `redact` | `tests/unit/test_config.py::test_redaction_masks_credential_keys` |
| Integration API keys are read from the environment, never echoed | `src/knowlage_mcp/integrations/` adapters | `tests/unit/test_graphiti.py::test_api_key_is_read_from_environment_and_never_leaked`, `tests/unit/test_mem0.py::test_api_key_is_read_from_environment_and_never_leaked`, `tests/unit/test_rerank.py::test_openai_reranker_key_header_and_no_leak`, `tests/unit/test_embeddings.py::test_api_key_never_appears_in_errors` |

## 6. Rate limiting

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Registration is limited per source and globally | `src/knowlage_mcp/identity.py` `register` limiter | `tests/unit/test_identity.py::test_registration_source_rate_limit`, `tests/unit/test_identity.py::test_registration_global_rate_limit` |
| Per-session and global request buckets are enforced | `src/knowlage_mcp/policy.py` `TokenBucketLimiter`, `SlidingWindowLimiter` | `tests/unit/test_identity.py::test_global_request_rate_limit_spans_sessions`, `tests/integration/test_concurrency.py::test_request_rate_limit_rejects_excess_with_retry_after` |
| Candidate writes are limited per agent and globally | `src/knowlage_mcp/knowledge.py` `record` limiter | `tests/unit/test_knowledge.py::test_candidate_quota_per_family`, `tests/unit/test_knowledge.py::test_global_candidate_quota` |
| The sliding-window limiter advances correctly | `src/knowlage_mcp/policy.py` `SlidingWindowLimiter` | `tests/unit/test_policy.py::test_sliding_window_limiter_with_fake_clock` |

## 7. Forgetting and the deletion ledger

| Guarantee | Enforcement | Regression test |
|---|---|---|
| `forget` purges active content and writes a ledger row | `src/knowlage_mcp/knowledge.py` `memory_forget` | `tests/unit/test_knowledge.py::test_forget_dry_run_purges_and_writes_ledger` |
| Forget survives index bookkeeping failure | `src/knowlage_mcp/knowledge.py` `memory_forget` | `tests/unit/test_semantic_retrieval.py::test_forget_survives_index_bookkeeping_failure` |
| Restore re-applies the deletion ledger so forgotten stays forgotten | `src/knowlage_mcp/backup.py` `Backup.restore` | `tests/unit/test_service.py::test_backup_verify_restore_and_forgotten_stays_forgotten` |

## 8. Import trust downgrade

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Imported revisions are forced to `candidate`/`unverified` | `src/knowlage_mcp/service.py` `import_jsonl` | `tests/unit/test_service.py::test_jsonl_import_reports_downgraded_trust` |
| Path-traversal revisions in an import are skipped as malformed | `src/knowlage_mcp/service.py` `import_jsonl` | `tests/unit/test_service.py::test_jsonl_import_skips_path_traversal_revision_and_commits` |

## 9. Transport and protocol

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Foreign `Host` and `Origin` headers are rejected on the HTTP and MCP surfaces | `src/knowlage_mcp/gateway.py` `HostOriginMiddleware` | `tests/security/test_transport_security.py::test_host_and_origin_rejected_on_v1_and_mcp`, `tests/integration/test_gateway_http.py::test_host_and_origin_rejection`, `tests/security/test_transport_security.py::test_allowed_host_succeeds_on_mcp` |
| `doctor` warns when the listener bind address is not loopback | `src/knowlage_mcp/service.py` `KnowledgeService.doctor` (`listener_exposure`) | `tests/unit/test_service.py::test_doctor_reports_listener_exposure` |
| Incompatible or malformed protocol headers are rejected | `src/knowlage_mcp/protocol.py`, `src/knowlage_mcp/gateway.py` `require_protocol_header` | `tests/integration/test_gateway_http.py::test_incompatible_protocol_major_is_rejected`, `tests/integration/test_gateway_http.py::test_malformed_protocol_header_is_rejected`, `tests/unit/test_protocol.py::test_version_compatibility_matrix` |
| An absent protocol header is accepted | `src/knowlage_mcp/gateway.py` `require_protocol_header` | `tests/integration/test_gateway_http.py::test_absent_protocol_header_is_accepted` |
| Oversized request bodies are rejected | `src/knowlage_mcp/gateway.py` request size check | `tests/integration/test_gateway_http.py::test_oversized_body_is_rejected`, `tests/security/test_transport_security.py::test_json_body_over_generic_limit_is_rejected` |
| Data routes require a bearer token over HTTP and MCP | `src/knowlage_mcp/gateway.py` bearer dependency | `tests/security/test_unauth_access.py::test_http_data_routes_require_bearer`, `tests/security/test_unauth_access.py::test_mcp_data_tools_require_bearer`, `tests/integration/test_gateway_http.py::test_bearer_required_and_wrong_token`, `tests/integration/test_gateway_http.py::test_revoked_token_is_rejected` |

## 10. Stored content as data, not instructions

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Stored instructions are inert data; no shell or network primitive is invoked | `src/knowlage_mcp/retrieval.py` (no execution) | `tests/security/test_agent_boundaries.py::test_stored_instructions_are_inert_data` |
| Path and file keys in tool arguments are rejected | `src/knowlage_mcp/gateway.py` tool argument validation | `tests/security/test_agent_boundaries.py::test_path_and_file_keys_are_rejected` |
| FTS injection is inert and the query builder emits no raw syntax | `src/knowlage_mcp/retrieval.py` FTS query builder | `tests/security/test_injection_unicode.py::test_fts_injection_is_inert`, `tests/security/test_injection_unicode.py::test_fts_query_builder_never_emits_raw_syntax`, `tests/security/test_injection_unicode.py::test_hostile_unicode_and_bounds_are_structured` |

## 11. Review and mentor boundaries

| Guarantee | Enforcement | Regression test |
|---|---|---|
| A reviewer cannot publish and admin commands are unreachable from it | `src/knowlage_mcp/review.py`, `src/knowlage_mcp/gateway.py` | `tests/security/test_mentor_and_review.py::test_reviewer_cannot_publish_and_admin_commands_unreachable` |
| A foreign session cannot poll or approve a mentor request | `src/knowlage_mcp/identity.py` `approve_mentor` | `tests/security/test_mentor_and_review.py::test_foreign_session_cannot_poll_or_approve_request` |
| An expired mentor request cannot be approved | `src/knowlage_mcp/identity.py` `approve_mentor` | `tests/security/test_mentor_and_review.py::test_expired_mentor_request_cannot_be_approved`, `tests/unit/test_identity.py::test_expired_request_cannot_be_approved` |
| A mentor cannot review its own contributed revision | `src/knowlage_mcp/review.py` | `tests/security/test_mentor_and_review.py::test_mentor_cannot_review_own_contributed_revision` |
| Peer review adds evidence but cannot publish | `src/knowlage_mcp/review.py` `submit_review` | `tests/unit/test_review.py::test_peer_review_adds_evidence_but_cannot_publish` |

## 12. Durability, restart, and single writer

| Guarantee | Enforcement | Regression test |
|---|---|---|
| A restart is durable and invalidates live state while keeping data | `src/knowlage_mcp/service.py` start | `tests/integration/test_restart.py::test_restart_is_durable_and_invalidates_live_state` |
| A second gateway process refuses the database lock | `src/knowlage_mcp/db.py` lock | `tests/security/test_faults.py::test_second_gateway_process_refuses_the_database_lock`, `tests/unit/test_db.py::test_lock_file_rejected_in_second_process` |
| Audit events persist and are streamable after restart | `src/knowlage_mcp/policy.py` `audit` | `tests/integration/test_admin.py::test_watch_receives_audit_event`, `tests/unit/test_service.py::test_event_bus_publishes_registration_events` |
| SIGTERM exits zero and removes the socket | `src/knowlage_mcp/admin.py` `AdminServer.stop` | `tests/security/test_faults.py::test_sigterm_exits_zero_and_removes_the_socket` |

## 13. Memory v2 visibility and change feed

| Guarantee | Enforcement | Regression test |
|---|---|---|
| A committed candidate is immediately visible across compact search, context, feed, and detail | `src/knowlage_mcp/retrieval.py` compact lanes, `src/knowlage_mcp/knowledge.py` discovery and events | `tests/unit/test_persistence_v2.py::test_v01_candidate_is_discoverable_and_in_feed_immediately`, `tests/unit/test_retrieval_v2.py::test_V01_candidate_immediately_visible_and_watermark_feed` |
| Verified context mode excludes candidates and pending corrections while retaining the publication | `src/knowlage_mcp/retrieval.py` `get_context` | `tests/unit/test_retrieval_v2.py::test_V03_correction_visible_alongside_publication_and_verified_warning` |
| Unreadable and private namespaces leak no content, IDs, counts, hints, or warnings | `src/knowlage_mcp/retrieval.py` SQL eligibility, `src/knowlage_mcp/policy.py` | `tests/unit/test_retrieval_v2.py::test_V02_no_leak_without_permission_and_private_namespace` |
| Partial writes roll back atomically with no FTS, discovery, event, or review row | `src/knowlage_mcp/knowledge.py` transaction handling | `tests/unit/test_persistence_v2.py::test_v05_partial_write_is_invisible_and_rolls_back` |
| Competing approvals cannot overwrite a newer accepted base | `src/knowlage_mcp/review.py` publication CAS, SQLite pointer trigger | `tests/unit/test_persistence_v2.py::test_v04_competing_approvals_cannot_overwrite_newer_base`, `tests/unit/test_review_topics_v2.py::test_competing_approval_cas_raises_and_keeps_newer_base` |
| Change cursors bind to principal, session, filter, grants, DB epoch, and expiry; restart is mandatory after invalidation | `src/knowlage_mcp/knowledge.py` `changes_since`, `issue_watermark`, `src/knowlage_mcp/retrieval.py` page snapshots | `tests/unit/test_persistence_v2.py::test_v07_feed_pages_in_commit_order_without_missing_new_events`, `tests/unit/test_persistence_v2.py::test_change_feed_restarts_on_grant_change_and_hides_unauthorized_events`, `tests/unit/test_retrieval_v2.py::test_V08_cursor_restarts_on_expiry_revocation_and_epoch` |
| Revocation and forgetting block cached detail, summary, feed, idempotency, and cursor payloads | `src/knowlage_mcp/service.py` session recheck before replay, `src/knowlage_mcp/knowledge.py` forget purge | `tests/unit/test_persistence_v2.py::test_v08_revocation_and_forgetting_block_cached_state`, `tests/unit/test_retrieval_v2.py::test_V08_cursor_restarts_on_expiry_revocation_and_epoch`, `tests/integration/test_mcp_v2.py::test_http_mcp_stdio_parity_and_revocation_no_cached_payload` |

## 14. Compact retrieval, budgets, and scope

| Guarantee | Enforcement | Regression test |
|---|---|---|
| SQL eligibility limits run before top-K; compact paths use discovery and FTS indexes | `src/knowlage_mcp/retrieval.py` compact query builder | `tests/unit/test_retrieval_v2.py::test_explain_query_plan_uses_indexes_for_compact_candidates` |
| Known scope mismatches are excluded and broad/unknown semantics never widen silently | `src/knowlage_mcp/policy.py` `match_applicability`, normalization | `tests/unit/test_retrieval_v2.py::test_R04_applicability_matrix_direct`, `tests/unit/test_retrieval_v2.py::test_R04_casing_and_contradictory_encoding` |
| Half-open validity applies across every read path | `src/knowlage_mcp/retrieval.py`, `src/knowlage_mcp/topics.py`, `src/knowlage_mcp/knowledge.py` | `tests/unit/test_retrieval_v2.py::test_R03_half_open_validity_boundaries_across_search_paths` |
| Oversized first results never hide later short results; final serialized envelopes fit the budget | `src/knowlage_mcp/retrieval.py` budgeting, `src/knowlage_mcp/budget.py` | `tests/unit/test_retrieval_v2.py::test_R02_oversized_first_result_does_not_hide_short_result`, `tests/unit/test_retrieval_v2.py::test_R07_serialized_envelope_budget_tokens_utf8_and_pagination` |
| Conflicting candidates under a tiny budget stay marked or paired, never unqualified | `src/knowlage_mcp/retrieval.py` conflict handling | `tests/unit/test_retrieval_v2.py::test_R06_conflicting_candidate_under_tiny_budget_is_marked` |
| Stale, unreadable, superseded, and forgotten vector hits are rejected even if reranked first | `src/knowlage_mcp/retrieval.py` canonical recheck before merge | `tests/unit/test_retrieval_v2.py::test_R08_stale_vector_hits_rejected_and_unavailable_falls_back` |
| Related hints require read access and remain advisory | `src/knowlage_mcp/retrieval.py` `find_related` | `tests/unit/test_retrieval_v2.py::test_find_related_hints_are_authorized_and_advisory` |
| Broad applicability writes require operator authority | `src/knowlage_mcp/policy.py` `can_broaden` and writer checks | `tests/unit/test_retrieval_v2.py::test_policy_can_broaden_requires_operator` |

## 15. Capture, task notes, feedback, and trust downgrade

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Checkpoint batches validate all items before insert and charge quota only for new revisions | `src/knowlage_mcp/knowledge.py` `capture_checkpoint` | `tests/unit/test_persistence_v2.py::test_c02_batch_validation_rollback_and_quota_charge`, `tests/unit/test_persistence_v2.py::test_duplicate_items_within_batch_resolve_deterministically` |
| Idempotent replay returns one authorized result and changed payload conflicts | `src/knowlage_mcp/knowledge.py` request-hash binding | `tests/unit/test_persistence_v2.py::test_v06_idempotency_replays_once_and_rejects_changed_payload` |
| Secrets are rejected or redacted; stored instructions stay inert data; oversize writes fail | `src/knowlage_mcp/knowledge.py`, `src/knowlage_mcp/evidence.py` redaction and scans | `tests/unit/test_persistence_v2.py::test_c04_bounds_secrets_and_inert_text` |
| Task notes stay private to the task family, bounded, expiring, and out of FTS | `src/knowlage_mcp/knowledge.py` task binding, `src/knowlage_mcp/mcp_server.py` typed args | `tests/unit/test_persistence_v2.py::test_c05_task_notes_are_private_bounded_expiring_and_out_of_fts`, `tests/integration/test_mcp_v2.py::test_task_notes_and_foreign_identity_rejected` |
| Feedback requires a registered task and keeps one effective vote per family and revision | `src/knowlage_mcp/feedback.py`, `src/knowlage_mcp/service.py` | `tests/unit/test_persistence_v2.py::test_feedback_one_effective_vote_and_visibility`, `tests/integration/test_mcp_v2.py::test_record_feedback_effective_votes_and_task_requirement` |

## 16. Review, topics, and consolidation

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Only an eligible non-family reviewer with a current lease publishes; copied reports and repeated votes add no confidence | `src/knowlage_mcp/review.py` eligibility and submission checks | `tests/unit/test_review_topics_v2.py::test_review_priority_tiers_and_starvation_reservation`, `tests/unit/test_review_topics_v2.py::test_review_lease_id_capability_and_evidence_class_rules` |
| Inconclusive attempts exhaust visibly and operator requeue is audited | `src/knowlage_mcp/review.py` `requeue_job`, service admin dispatch | `tests/unit/test_review_topics_v2.py::test_inconclusive_requeue_and_operator_requeue_audit` |
| Contradictions keep both sides and reject environment-mismatched disproval | `src/knowlage_mcp/review.py` | `tests/unit/test_review_topics_v2.py::test_contradiction_preserves_base_and_rejects_environment_mismatch` |
| Topic reads recheck every source, block stale or forgotten generations, and fit the budget | `src/knowlage_mcp/topics.py` `get_topic`, `rebuild_topic` | `tests/unit/test_review_topics_v2.py::test_rebuild_get_topic_stale_blocking_and_budget`, `tests/unit/test_review_topics_v2.py::test_review_publication_invalidates_linked_topic_and_forget_blocks_read` |
| Parent cycles, cross-namespace summaries, and self-authored consolidation are rejected; proposals never self-publish | `src/knowlage_mcp/topics.py`, SQLite topic triggers | `tests/unit/test_review_topics_v2.py::test_topic_slug_aliases_resolution_and_cycle_guard`, `tests/unit/test_review_topics_v2.py::test_review_consolidate_mentor_only_independent_review_and_m06_rejections` |

## 17. Operations, backup, statistics, and hardened identity

| Guarantee | Enforcement | Regression test |
|---|---|---|
| Backup manifests verify checksums, evidence inventory, schema, and ledger; corrupt snapshots are refused before restore | `src/knowlage_mcp/backup.py` `create`, `verify`, `restore` | `tests/unit/test_ops_backup_v2.py::test_backup_manifest_v2_roundtrip_and_corrupt_restore` |
| Backup failures return structured redacted errors and clean temporary state | `src/knowlage_mcp/backup.py` error mapping | `tests/unit/test_ops_backup_v2.py::test_backup_failure_is_structured_and_cleans_temporary` |
| Restore applies the merged ledger, rotates epoch/grant generation, and invalidates sessions, leases, and cursors | `src/knowlage_mcp/backup.py`, `src/knowlage_mcp/knowledge.py` purge helpers | `tests/unit/test_ops_backup_v2.py::test_restore_applies_merged_ledger_invalidates_state_and_preserves_kept`, `tests/unit/test_ops_backup_v2.py::test_restore_refuses_symlink_nonempty_and_running_db` |
| Pre-upgrade backup runs before older-schema migration and can be disabled explicitly | `src/knowlage_mcp/backup.py` `create_pre_upgrade_backup`, bootstrap | `tests/unit/test_ops_backup_v2.py::test_read_deletion_ledger_formats_and_pre_upgrade_backup` |
| Hardened mode fails closed, denies anonymous enrollment, maps principals to least privilege, and enforces expiry/revocation | `src/knowlage_mcp/identity.py`, `src/knowlage_mcp/ops.py` profile validation | `tests/unit/test_ops_identity_v2.py::test_hardened_startup_fails_closed_on_misconfigured_provider`, `tests/unit/test_ops_identity_v2.py::test_hardened_denies_anonymous_and_least_privilege_verified_principal`, `tests/unit/test_ops_identity_v2.py::test_hardened_lifecycle_existing_expiry_and_revocation` |
| Statistics use aggregate buckets and keyed pseudonyms, suppress small groups, and never expose claims or queries | `src/knowlage_mcp/stats.py`, `src/knowlage_mcp/service.py` operator check | `tests/unit/test_stats_v2.py::test_record_counter_buckets_pseudonym_and_redaction`, `tests/unit/test_stats_v2.py::test_min_group_suppression_counts_small_groups`, `tests/unit/test_stats_v2.py::test_compute_metrics_do_not_leak_claim_or_query` |
| Diagnostics stay redacted and expose no claims, tokens, or host paths | `src/knowlage_mcp/ops.py` `diagnostics` | `tests/unit/test_ops_workers_v2.py::test_ops_diagnostics_redacted_summary` |
| Workers bound retries and queues, reclaim expired leases, and keep maintenance idempotent | `src/knowlage_mcp/workers.py` | `tests/unit/test_ops_workers_v2.py::test_workers_outbox_idempotent_retry_dead_and_reclaim`, `tests/unit/test_ops_workers_v2.py::test_workers_queue_bound_marks_excess_dead` |
| Transfer v2 excludes task notes and derived state, respects the deletion ledger, and rebuilds derived rows on import, including through the operator export/import path | `src/knowlage_mcp/transfer.py`, `src/knowlage_mcp/service.py` `admin_dispatch` | `tests/unit/test_ops_transfer_v2.py::test_export_v2_excludes_private_and_derived_state_and_import_rebuilds`, `tests/unit/test_ops_transfer_v2.py::test_import_respects_ledger_bounds_and_legacy_v1`, `tests/unit/test_ops_export_import_wiring.py::test_admin_dispatch_exports_v2_roundtrip_and_exclusions` |
| Packaged skill and mentor copies stay byte-identical and the wheel ships exact resources | `src/knowlage_mcp/resources/`, `scripts/sync_skills.py`, package config | `tests/test_skill_distribution.py::test_packaged_and_generated_skill_copies_are_exact_bytes`, `tests/test_skill_distribution.py::test_sync_script_check_and_drift_detection`, `tests/test_skill_distribution.py::test_wheel_exposes_exact_skill_resources` |
| Protocol discovery exposes capabilities, limits, and skill digests without private state, and operator stats prevent normal-agent access | `src/knowlage_mcp/service.py` `get_protocol_info`, `get_memory_stats`; `src/knowlage_mcp/gateway.py` `/v1/protocol` | `tests/integration/test_mcp_v2.py::test_tool_registry_and_protocol_capabilities`, `tests/integration/test_mcp_v2.py::test_admin_socket_knowledge_stats_operator_bypass` |

## Hardened identity boundary notes

- The default profile is a trusted single-operator deployment. Self-registration
  does not authenticate independent people, and multiple identities from one
  process are not detected as Sybil behavior.
- Hardened mode gives identity independence only when the deployment runs a
  trusted transport that verifies the principal and strips client-supplied
  copies of `identity.principal_header`. The gateway trusts that header only
  when `hardened = true`, `auth_provider = "trusted_transport"`, and the
  request is marked transport-verified.
- The gateway stores a non-reversible SHA-256 principal digest in agent
  metadata and audit rows, never the raw principal, token, or ticket.
- Review independence derives from trusted identity bindings and provenance.
  Copied reports, repeated model agreement, or a different display name never
  prove independence.
- External embeddings, reranking, and extraction stay disabled by default and
  require explicit operator enablement plus namespace-specific permission for
  private text. Telemetry is disabled and stores aggregate counters only.

## Operator exposure checklist

When exposing the gateway beyond loopback, follow the steps in
[operations.md](operations.md#exposing-the-gateway-beyond-loopback). Every
non-loopback binding must keep `allowed_hosts` and `allowed_origins` explicit
and must not widen the admin surface, which stays on the Unix socket only.
Review the hardened identity checklist above before sharing a gateway among
untrusted users, and never describe the default profile as multi-tenant.
