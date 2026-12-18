# ARGUS | Release acceptance (21A)

Traceability from every roadmap task (00A to 22C) and every core feature to a passing local check or a named
blocker, the connector verification state, the observed results of the integrated acceptance suite and the
explicit exceptions. Counts and test names only: no workplace data, credentials or query results (`AGENTS.md`).

**Overall status: locally accepted; site acceptance pending**

Release decision rule: release is **blocked while any mandatory site check is `pending`, `fail` or
`unavailable`** (`internal_validation_checklist.md`, recording rules), while any release-gate check fails or any
`20C-D` xfail is open (`isolation_release_gate.md`), and while any exception below is classified *blocking*.
Local checks can only bring a task to `site_pending` or `review` (D-011, D-012); no aggregate pass is recorded
from this checkout. Activation of production publication remains a separate owner decision (D-014).

Consistency of this file with `tasks.json` and `progress.json` is enforced by
`python deploy/tools/acceptance_matrix.py` (run by `backend/tests/acceptance/test_acceptance_matrix.py`): every
task listed once with its owner and current status, verdicts following the status, cited tests existing, defect
ids matching the suite, and no connector marked verified without local evidence.

## How to run

```bash
cd backend && uv run pytest tests/acceptance tests/contract -rxX   # 21A suite + contract checks + 20C gate
cd backend && uv run pytest                                          # full backend suite
python deploy/tools/acceptance_matrix.py                             # matrix consistency (stdlib)
cd frontend && npm test                                              # UI checks cited below
```

The acceptance suite (`backend/tests/acceptance/`, marker `acceptance`, part of the normal suite) drives the real
app with every module enabled, the real runners and a real `Worker` through the HTTP API over a tmp file export
of 98 rows (4 opaque subjects, 8 UTC days, one denser day). Faults are injected outside the product: a wrapper
around the real adapter factory (source down, stream broken after N pages, process killed, call held), a model
provider configured through the admin API on a loopback port with nothing listening (genuine connection
refused), real scratch quotas, restarts as new app and worker instances over the same state with an injected
lease clock, and threads for concurrency. Every limit is an explicit test value (P-007), not policy.

## Observed results

Run on a clean checkout of HEAD `e5e3960` plus the 21A files (2026-12-18; 3 min 41 s for both suites). The same
suites also pass on the lead's uncommitted 21B working tree after adding the two new 21B routes to the 20C gate's
body table; `ruff` there reports only findings in uncommitted 21B files.

| Suite | Result |
|---|---|
| `tests/acceptance` | 39 tests: 39 passed, 0 xfail, 0 failed (21A-D1, 21A-D2, 21A-D3 fixed) |
| `tests/contract` (hygiene, coverage conformance, source status, 20C gate) | 127 tests: 118 passed, 9 strict xfail (the documented 04D conformance gaps), 0 failed, 0 xpassed; 20C gate 26/26 |
| `uv run ruff check src tests` | All checks passed |

| Scenario | Check | Observed |
|---|---|---|
| Model provider down | `backend/tests/acceptance/test_acceptance_disconnected.py::test_run_completes_and_records_the_failed_background_review` | Run `complete`; background review of the top candidate `unavailable`/`connection_failed`, no draft; ledger shows 1 route, 0 tokens. |
| | `backend/tests/acceptance/test_acceptance_disconnected.py::test_non_model_features_work_while_the_model_is_down` | Timeline (8 days, exact counts), deviations stored, daily summaries exact, reconciliation 0 omitted, report draft builds. |
| | `backend/tests/acceptance/test_acceptance_disconnected.py::test_every_model_feature_reports_unavailable_with_the_transport_code` | Review, challenge, narrative, plan, ask and rule proposal all `unavailable`/`connection_failed` with no text; deterministic challenge checks still `passed`; finding stays version 1. |
| | `backend/tests/acceptance/test_acceptance_disconnected.py::test_model_connection_test_reports_the_failure_and_status_stays_configured` | Connection test `failed` with a code, models listed unknown (null); task status `configured`, probe `failed`. |
| Source disconnected mid-run | `backend/tests/acceptance/test_acceptance_disconnected.py::test_source_disconnected_mid_run_is_a_gap_then_resumes_after_reconnect` | Days 5-8 `not_committed`, events null (never 0); run `partial` "4 windows failed"; source `disconnected` with last success kept; reconciliation 8 subject-days `source_failure`; resume while still down stays `partial` with 4 committed; after reconnect the resume reads exactly 4 windows, `complete`, counts equal the export, 8 checkpoints, source `connected` with failure history kept. |
| Expired references | `backend/tests/acceptance/test_acceptance_expired.py` (6 tests) | Purge removed 8 checkpoints, 0 findings, 0 retained evidence; after restart the finding opens unchanged; the preserved reference is `preserved` (excerpt readable, intact), the other `unresolved`/`run_data_expired`; timeline, summaries, correlation, candidates, deviations, events report `expired`; reconciliation `expired`, omitted null, acknowledgement required; challenge labels the claim `unresolved`; report shows `preserved`/`unresolved`, sign-off refused (409) until acknowledged, HTML export renders the unresolved state without scripts. |
| Source failure mid-window | `backend/tests/acceptance/test_acceptance_source_failure.py::test_stream_breaking_mid_window_is_a_failed_gap_and_resumes_to_parity` | Stream broke after 2 pages of day 6: window `not_committed`, events null (not 2, not 0), `window_gaps` row `failed`/`SourceDown`; run `partial`; reconciliation 2 subject-days `source_failure`; compare with an identical clean run: 14 matched, `{source_failure: 2}`; no deviation scored and no candidate on the failed day; resume reads 1 window, compare 16/16 matched. |
| Low disk | `backend/tests/acceptance/test_acceptance_low_disk.py::test_scratch_quota_pauses_with_checkpoint_and_resume_after_raise_completes` | Quota 30,000 bytes: `paused`/`scratch_quota_exceeded` with the measured bytes (36,762) and "3 of 8 windows committed", lease released, scratch removed, committed counts exact, remaining null (never 0); a resume on the same quota committed 3 more and paused again (6 of 8; scratch is per attempt), nothing lost or repeated; after the quota raise and an app restart the resume read only the 2 missing windows, `complete`, 8 checkpoints, exact counts, 3 claims. |
| | `backend/tests/acceptance/test_acceptance_low_disk.py::test_full_scratch_volume_pauses_before_reading` | Total scratch limit nearly used by another occupant: `paused` before any page read, 0 windows, the other occupant untouched. |
| Restart | `backend/tests/acceptance/test_acceptance_restart.py::test_killed_worker_is_recovered_once_and_resumes_without_duplicates` | Killed during day 5: status stays `running` while the dead lease is live and no second worker can start; after expiry recovery to `paused`/`worker_interrupted` "4 of 8 windows committed", leftover scratch removed, 1 recovery; resume reads 4 windows; claims `worker-1`, `worker-2`; 8 checkpoints; superseded instance cannot renew. |
| | `backend/tests/acceptance/test_acceptance_restart.py::test_clean_shutdown_pauses_at_the_window_boundary_and_restart_resumes` | Stop during day 3: `paused`/`worker_stopped`, 2 committed (the window in flight is abandoned, not half-counted), lease released, restart resumes at once and reads 6 windows. |
| | `backend/tests/acceptance/test_acceptance_restart.py::test_findings_and_finished_jobs_are_idempotent_across_restarts` | Same keep request after restart: 200 with the same finding; 1 finding; a new worker claims nothing. |
| Concurrent access | `backend/tests/acceptance/test_acceptance_concurrent.py` (6 pass) | Two analysts and an approver in parallel; worker thread runs both runs while progress is polled (monotonic, never above 8, exact final timelines); identical concurrent launches make 1 run each (2 jobs total); identical concurrent keeps make 1 finding each; cross-case ids answer 404 on 6 routes and a foreign launch; no other case's subjects, case or job ids in events, subjects, candidates, deviations, report or source status. The concurrent replays answer 200 with the same run / finding (21A-D2, 21A-D3 fixed). |
| Matrix | `backend/tests/acceptance/test_acceptance_matrix.py` | Tool reports no inconsistency; 13 structural negative cases each detected. |

## Exceptions

Explicit exceptions found or confirmed by 21A (source lines at `e5e3960`). Each is a strict xfail in the suite (it fails the day it is fixed,
forcing this list to be updated) or a documented gap. None is a data-integrity or isolation failure: no
duplicate run, finding or window and no cross-case read was observed.

| ID | Exception | Where | Owner | Classification |
|---|---|---|---|---|
| 21A-D1 | After any resume (budget, quota, failure, restart) the analytics and discovery pass sees only the windows read in the latest attempt: earlier committed days become `excluded_gap`/`features_expired` (per-day features live in attempt scratch, removed between attempts), so deviations and candidates differ from an uninterrupted run (observed: the clean run's day-6 candidate is missing after resume). Truthful labels, never invented values, but interrupted runs lose their analysis. | `backend/src/argus/pipeline/features.py:102` (`read_features`: this attempt only), `backend/src/argus/analytics/store.py:135`; test `backend/tests/acceptance/test_acceptance_source_failure.py::test_analytics_after_resume_match_a_clean_run` | Data (Tributary) with ML (Gauss) | Fixed (Gauss): per-window features persisted for the job inside the checkpoint transaction (`window_subject_days`, `window_action_days`, `window_process_days`, migration 0032; categorical action keys, keyed application digests, D-022); the test now passes |
| 21A-D2 | A concurrent replay of `POST /selections/{id}/launch` with the same Idempotency-Key and body answers 409 `idempotency_conflict` ("used for a different request") instead of 200 with the same run. One run only is created. Sequential replays are correct. | `backend/src/argus/api/selections.py:316` (`if not created` raises 409; read-then-write under a deferred SQLite transaction); test `backend/tests/acceptance/test_acceptance_concurrent.py::test_zz_concurrent_identical_launches_answer_the_same_run` | Core (Keel) | Fixed (Delphi): idempotent creates take the write lock before the replay check (`backend/src/argus/db/idempotency.py`); the test now passes |
| 21A-D3 | A concurrent replay of `POST /investigations/{job}/findings` with the same key and body fails 500 `internal_error` (primary-key race between the existence check and the insert) instead of 200 with the same finding. One finding only is stored; a later retry answers 200. | `backend/src/argus/api/discovery_routes.py:393` (check) and the insert in `backend/src/argus/discovery/findings.py:66`; test `backend/tests/acceptance/test_acceptance_concurrent.py::test_zz_concurrent_identical_keeps_answer_the_same_finding` | AI (Delphi) | Fixed: as 21A-D2 (also the selection-finding, investigation and assistant launches); the test now passes |

Observations (no test failure, recorded for the owners):

- `GET /findings/{fid}/evidence` reports a preserved reference as `expired`/`run_data_expired` after the run data
  expires, while `GET /cases/{id}/references`, the challenge and the report show it as `preserved` with its
  excerpt. Both are truthful; the finding evidence view does not consult preserved excerpts (08A predates 17A).
  Owner AI (Delphi) / Core (Keel).
- `Worker.stop` is documented as pausing "at its next window boundary"; observed: the window in flight is
  abandoned uncommitted and read again on resume (correct, never half-counted). Wording only. Owner Core (Keel).
- Background model review needs provider `max_concurrent` and `max_queued` and a job token budget; without them it
  is recorded `unavailable`/`inference_limits_unset` (by design, 07C). Sites must set them for background review.
- Existing documented gaps carried forward unchanged: the 9 strict xfails of the coverage conformance suite
  (`coverage_conformance.md`), 17C formats not opened in office software, 12C no exception import / approver UI,
  15B command rules cannot replay, 10C fingerprints kept in page memory only.

## Connectors

Never marked verified from local checks alone (D-011). "verified locally (throwaway server)" means the driver
was exercised against a disposable local database server by the 03D integration tests; it is **not** site
verification, which needs the real UAM views and native counts.

| Connector | Adapter | Verdict | Local evidence | Site check needed |
|---|---|---|---|---|
| PostgreSQL | sql | verified locally (throwaway server) | `backend/tests/test_adapters_sql_integration.py::test_native_count_matches_streamed_count_with_duplicate_timestamps` (needs `ARGUS_TEST_PG_DSN`; skipped otherwise) | Reconcile against the real approved views (03D, `docs/sources/sql.md`) |
| MySQL | sql | verified locally (throwaway server) | `backend/tests/test_adapters_sql_integration.py::test_adapter_session_refuses_writes` (needs `ARGUS_TEST_MYSQL_DSN`; skipped otherwise) | As PostgreSQL |
| SQL Server | sql | unverified | unit tests only (`backend/tests/test_adapters_sql.py`); libodbc missing locally | Driver install and real views |
| Elasticsearch | elastic | unverified | fake cluster only (`backend/tests/test_adapters_elastic.py`) | Native totals, read-only role (03B) |
| OpenSearch | elastic | unverified | fake cluster only (`backend/tests/test_adapters_elastic.py`) | Native totals, read-only role (03B) |
| Splunk | splunk | unverified | fake API only (`backend/tests/test_adapters_splunk.py`) | Approved native search comparison (03C) |
| REST connectors | rest | unverified | fake APIs only (`backend/tests/test_adapters_rest.py`) | Each real connector (03E) |
| File export (real exports) | file_export | unverified | tmp structural exports only (`backend/tests/test_adapters_file_export_import.py`, this suite) | Real authorized export reconciled to native counts (03A) |
| Model routes (OpenAI-compatible / REST) | inference | unverified | scripted models and refused connections only (`backend/tests/test_inference_service.py`, this suite) | Real internal endpoint, CA, approved routes (07A/07B) |

## Core features

| Feature | Local check(s) | Named blocker |
|---|---|---|
| Scope approval before any read; idempotent launch | `backend/tests/test_runs_single_source.py::test_out_of_scope_requests_fail_before_any_adapter_is_built`, `backend/tests/test_jobs_api.py::test_repeated_key_with_same_body_returns_same_job`, `backend/tests/acceptance/test_acceptance_concurrent.py::test_concurrent_identical_launches_make_one_run_each` | Real approver, real export (05A); 21A-D2 response code |
| Coverage truth (gaps never zero) | `backend/tests/contract/test_coverage_conformance.py::test_permission_denied_is_a_gap_never_zero_and_source_stays_listed`, `backend/tests/acceptance/test_acceptance_source_failure.py::test_stream_breaking_mid_window_is_a_failed_gap_and_resumes_to_parity` | Per-connector site procedure (04D) |
| Disconnected source visible with last success | `backend/tests/contract/test_source_status.py::test_disconnected_source_keeps_last_success_date`, `backend/tests/acceptance/test_acceptance_disconnected.py::test_source_disconnected_mid_run_is_a_gap_then_resumes_after_reconnect` | Real source outage on a permitted test integration (VALIDATION check 6) |
| Model unavailable degrades, never invents | `backend/tests/acceptance/test_acceptance_disconnected.py::test_every_model_feature_reports_unavailable_with_the_transport_code`, `backend/tests/contract/test_isolation_release_gate.py::test_no_model_route_means_unavailable_without_network_io` | Real internal model route (07A) |
| Resume, pause, restart without duplicates | `backend/tests/acceptance/test_acceptance_restart.py::test_killed_worker_is_recovered_once_and_resumes_without_duplicates`, `backend/tests/test_worker_leases.py::test_restart_twice_after_crashes_recovers_each_claim_exactly_once` | Target Docker host restart (01A); 21A-D1 |
| Resource ceilings pause with checkpoint | `backend/tests/acceptance/test_acceptance_low_disk.py::test_scratch_quota_pauses_with_checkpoint_and_resume_after_raise_completes`, `backend/tests/test_perf_report.py::test_stopped_run_reports_checkpoint_and_remaining_scope` | Real five-year window on a real source (19A) |
| Evidence expiry vs preservation | `backend/tests/acceptance/test_acceptance_expired.py::test_evidence_shows_preserved_versus_unresolved`, `backend/tests/test_cases_preservation.py::test_after_source_expiry_preserved_and_unresolved_references_are_distinct` | Site retention periods (open site decision) |
| Case isolation and concurrent analysts | `backend/tests/acceptance/test_acceptance_concurrent.py::test_no_cross_case_leakage`, `backend/tests/contract/test_isolation_release_gate.py::test_other_case_gets_404_on_every_id_route_and_nothing_is_read` | Memory isolation check at site (20C) |
| Reconciliation and sign-off acknowledgement | `backend/tests/test_evaluation_reconcile.py::test_failed_windows_are_recorded_and_classified_source_failure`, `backend/tests/acceptance/test_acceptance_expired.py::test_report_renders_unresolved_states_and_sign_off_needs_acknowledgement` | 6-step site procedure (09C, `reconciliation.md`) |
| No publication from tests | `backend/tests/test_alerts_rollout.py::test_test_runs_never_create_alerts_even_when_production_is_authorized`, `backend/tests/test_discovery_api.py::test_discovery_has_no_publication_or_alert_path` | Owner authorization of production (D-014) |
| Deployment, backup, rollback | `backend/tests/test_ops_backup.py::test_round_trip_restores_state_findings_config_and_never_archives_secrets`, `backend/tests/test_ops_build.py::test_build_installs_only_from_supplied_packages` | `docker build --network none` on the target host (01A, 20B) |

## Task traceability

Status is the task's `progress.json` status (`-`: none). Verdicts: `accepted (local)` (done; acceptance fully
local), `local pass; gated` (review: implemented and locally tested, completion gated by prerequisites, D-012),
`site pending` (local checks pass; acceptance needs the named site input), `blocked` (assessed; waits on the
named condition), `open` (not started or this record).

| Task | Owner | Status | Local checks | Blockers | Verdict |
|---|---|---|---|---|---|
| 00A | Lead | done | `AGENTS.md`-documented commands; `backend/tests/contract/test_hygiene.py::test_repository_checkout_is_clean` | - | accepted (local) |
| 00B | Ops | done | `backend/tests/test_ops_inventory.py::test_outputs_and_missing_section` | - | accepted (local); 13 missing artifacts listed for site supply |
| 00C | QA | done | `backend/tests/contract/test_hygiene.py::test_repository_checkout_is_clean` | - | accepted (local) |
| 01A | Ops | site_pending | `backend/tests/test_ops_build.py::test_build_installs_only_from_supplied_packages`, `backend/tests/test_ops_build.py::test_compose_mounts_and_exposure` | Image build/run with `--network none` on the target Docker host (sandbox cannot mount) | site pending |
| 01B | Core | done | `backend/tests/test_api_modules.py::test_missing_capability_rejects_request_explicitly`, `backend/tests/test_modules_registry.py::test_absent_optional_module_is_hidden_with_affected_analyses` | - | accepted (local) |
| 01C | Core | done | `backend/tests/test_auth_access.py::test_non_member_gets_404_indistinguishable_from_missing`, `backend/tests/test_setup_mode.py::test_unconfigured_exposes_only_health_version_and_setup` | Enterprise auth remains a site decision | accepted (local) |
| 01D | Core | review | `backend/tests/test_worker_leases.py::test_restart_twice_after_crashes_recovers_each_claim_exactly_once`, `backend/tests/acceptance/test_acceptance_restart.py::test_killed_worker_is_recovered_once_and_resumes_without_duplicates` | Gated by 01A | local pass; gated |
| 02A | UI | done | `frontend/src/test/states.test.tsx`, `frontend/src/test/routing.test.tsx` | - | accepted (local) |
| 02B | UI | done | `backend/tests/test_api_settings_sources.py::test_saved_then_connected_then_saved_again`, `frontend/src/test/settings.test.tsx` | - | accepted (local) |
| 02C | UI | review | `backend/tests/test_workspace_api.py::test_restore_rechecks_scope_and_removes_inaccessible_ids_with_reasons`, `frontend/src/test/workspace.test.tsx`, `backend/tests/contract/test_isolation_release_gate.py::test_browser_storage_is_the_02c_allowlist` | Gated by 02A/05B | local pass; gated |
| 03A | Data | site_pending | `backend/tests/test_adapters_file_export_import.py::test_csv_accounting_scope_and_event_shape`, `backend/tests/test_adapters_file_export_staging.py::test_cleanup_removes_staged_copy_and_preserves_original` | Real authorized export reconciled to native count; cleanup on real scratch mount | site pending |
| 03B | Data | site_pending | `backend/tests/test_adapters_elastic.py::test_repeated_timestamps_across_pages_no_dupes_or_gaps_and_totals_reconcile` | Real Elasticsearch and OpenSearch native totals, read-only roles | site pending (connector unverified) |
| 03C | Data | site_pending | `backend/tests/test_adapters_splunk.py::test_job_lifecycle_scoped_search_bounded_pages_and_cleanup` | Approved native Splunk search comparison | site pending (connector unverified) |
| 03D | Data | site_pending | `backend/tests/test_adapters_sql.py::test_page_template_per_dialect_binds_every_value`, `backend/tests/test_adapters_sql_integration.py::test_native_count_matches_streamed_count_with_duplicate_timestamps` | Real UAM views; SQL Server driver (libodbc) | site pending (PostgreSQL/MySQL verified locally only) |
| 03E | Data | site_pending | `backend/tests/test_adapters_rest.py::test_unbounded_or_unsafe_retry_policies_are_rejected` | Each real REST connector | site pending (connector unverified) |
| 04A | Data | review | `backend/tests/test_pipeline_runner.py::test_single_source_counts_reconcile_at_date_boundaries`, `backend/tests/test_pipeline_runner.py::test_failed_window_is_a_gap_not_zero_and_resume_retries_only_it` | Gated by 03A/01D; date-boundary reconciliation on a real export | local pass; gated |
| 04B | Data | review | `backend/tests/test_pipeline_planner_snapshot.py::test_planned_resume_over_file_export_recomputes_changed_windows`, `backend/tests/acceptance/test_acceptance_source_failure.py::test_stream_breaking_mid_window_is_a_failed_gap_and_resumes_to_parity` | Gated by 04A/03B; real budgets; 21A-D1 | local pass; gated |
| 04C | Data | site_pending | `backend/tests/test_identity_resolve.py::test_declared_shared_account_stays_unresolved_even_with_one_subject`, `backend/tests/test_identity_frames.py::test_cross_source_copies_are_linked_not_removed` | Approved directory export, namespaces, lineage map | site pending |
| 04D | QA | site_pending | `backend/tests/contract/test_coverage_conformance.py::test_permission_denied_is_a_gap_never_zero_and_source_stays_listed`, `backend/tests/contract/test_source_status.py::test_disconnected_source_keeps_last_success_date`, `backend/tests/acceptance/test_acceptance_disconnected.py::test_source_disconnected_mid_run_is_a_gap_then_resumes_after_reconnect` | Per-connector site procedure (`coverage_conformance.md`); 9 documented xfails | site pending |
| 05A | Core | review | `backend/tests/test_runs_single_source.py::test_approved_account_estimate_launch_run_and_events`, `backend/tests/test_runs_single_source.py::test_out_of_scope_requests_fail_before_any_adapter_is_built` | Gated by 04A; real export, approver, deep links | local pass; gated |
| 05B | Core | review | `backend/tests/test_cases_selection.py::test_random_sample_without_replacement_reproducible_and_unknown_tenure_reported`, `backend/tests/test_selections_api.py::test_repeated_external_alert_creates_no_duplicate_work_and_never_launches`, `backend/tests/acceptance/test_acceptance_concurrent.py::test_concurrent_identical_launches_make_one_run_each` | Gated by 05A/04B; roster export; 21A-D2 | local pass; gated |
| 05C | UI | review | `backend/tests/test_api_run_control.py::test_per_subject_progress_is_measured_and_unknown_totals_stay_null`, `backend/tests/acceptance/test_acceptance_concurrent.py::test_progress_seen_during_the_run_is_monotonic_and_truthful`, `frontend/src/test/runControl.test.tsx` | Gated by 05B/04C; 21A-D1 | local pass; gated |
| 06A | ML | review | `backend/tests/test_analytics_baseline.py::test_flat_history_reports_no_z_but_absolute_change`, `backend/tests/test_analytics_baseline.py::test_cold_start_and_limited_support` | Gated by 05A; site analytics config; 21A-D1 | local pass; gated |
| 06B | ML | review | `backend/tests/test_analytics_changes.py::test_step_series_gives_one_change_point_on_the_exact_day_with_exact_windows` | Gated by 06A/04C | local pass; gated |
| 06C | ML | review | `backend/tests/test_analytics_cohorts.py::test_eligibility_reasons`, `backend/tests/test_analytics_cohorts.py::test_too_few_subjects_gives_no_peer_context_with_reason` | Gated by 06B/05B | local pass; gated |
| 07A | AI | site_pending | `backend/tests/test_inference_service.py::test_compatible_endpoint_returns_validated_structured_output`, `backend/tests/test_inference_service.py::test_redirect_is_not_followed`, `backend/tests/test_inference_service.py::test_disallowed_data_class_blocked_before_transmission` | Real internal endpoint, CA bundle, approved routes and classes | site pending |
| 07B | AI | site_pending | `backend/tests/test_inference_scoped_session.py::test_injected_instructions_cannot_add_tools_change_policy_or_widen_scope`, `backend/tests/test_inference_scoped_session.py::test_nonexistent_citation_is_retried_then_rejected` | Real model route with tool calling; redaction on real formats | site pending |
| 07C | AI | review | `backend/tests/test_inference_scheduler_jobs.py::test_offline_model_leaves_timeline_and_statistics_working`, `backend/tests/test_inference_scheduler_jobs.py::test_spent_inference_budget_survives_resume`, `backend/tests/acceptance/test_acceptance_disconnected.py::test_run_completes_and_records_the_failed_background_review` | Gated by 07B; provider limits and budgets | local pass; gated |
| 08A | AI | review | `backend/tests/test_discovery_api.py::test_review_produces_a_draft_with_verified_citations_inside_the_window`, `backend/tests/test_discovery_api.py::test_discovery_has_no_publication_or_alert_path` | Gated by 06A/07B; thresholds and top-K; 21A-D1, 21A-D3 | local pass; gated |
| 08B | ML | review | `backend/tests/test_discovery_policy.py::test_exhaustive_label_only_when_every_declared_stage_is_complete`, `backend/tests/test_discovery_policy.py::test_any_gap_makes_the_run_partial_with_reasons` | Gated by 08A/06B/07C | local pass; gated |
| 08C | AI | review | `backend/tests/test_discovery_challenge_api.py::test_contradicted_claim_is_removed_and_conflicting_evidence_displayed`, `backend/tests/test_discovery_challenge_api.py::test_unsupported_factual_claim_is_labeled_unresolved` | Gated by 08B | local pass; gated |
| 09A | ML | review | `backend/tests/test_correlation_links.py::test_strong_key_link_explains_keys_timing_uncertainty_and_independence`, `backend/tests/test_correlation_links.py::test_temporal_only_is_never_linked_and_only_reported_as_co_occurrence_when_requested` | Gated by 08A/04B/04C | local pass; gated |
| 09B | AI | review | `backend/tests/test_summaries_api.py::test_expired_and_disconnected_sources_are_marked_unavailable`, `backend/tests/test_summaries_api.py::test_subject_outside_the_run_is_refused_and_recorded`, `backend/tests/acceptance/test_acceptance_expired.py::test_run_derived_views_report_expired_not_reconstructed` | Gated by 09A/08B/05C | local pass; gated |
| 09C | QA | site_pending | `backend/tests/test_evaluation_reconcile.py::test_failed_windows_are_recorded_and_classified_source_failure`, `backend/tests/test_evaluation_reconcile.py::test_expired_run_data_is_reported_not_reconstructed`, `backend/tests/acceptance/test_acceptance_source_failure.py::test_stream_breaking_mid_window_is_a_failed_gap_and_resumes_to_parity` | 6-step site procedure (`reconciliation.md`) on real sources | site pending |
| 10A | UI | review | `backend/tests/test_api_timeline.py::test_timeline_days_after_a_real_run_and_cleanup_reports_scratch_gone`, `backend/tests/acceptance/test_acceptance_restart.py::test_findings_and_finished_jobs_are_idempotent_across_restarts`, `frontend/src/test/timeline.test.tsx` | Gated by 08A; real export, internal model route | local pass; gated |
| 10B | UI | review | `backend/tests/test_annotations_api.py::test_notes_stay_inside_the_run`, `frontend/src/test/explorer.test.tsx` | Gated by 10A/09A/05C | local pass; gated |
| 10C | UI | review | `backend/tests/test_api_evidence_refresh.py::test_repeated_retrieval_identifies_unchanged_changed_and_missing_records`, `frontend/src/test/review.test.tsx` | Gated by 10B/09B | local pass; gated |
| 11A | Detection | review | `backend/tests/test_commands_parse.py::test_powershell_encoded_command_is_flagged_not_decoded`, `backend/tests/test_commands_safety.py::test_no_interpreter_deserialization_or_file_access` | Gated by 06A; real Sysmon/4688/4104/EDR formats | local pass; gated |
| 11B | Detection | site_pending | `backend/tests/test_commands_review_api.py::test_summary_is_labelled_hypothesis_and_never_sees_encoded_content_or_secrets`, `backend/tests/test_alerts_commands.py::test_indicator_flags_alone_are_refused_as_a_basis` | commands.json, real process source, approved commands.summary route | site pending |
| 12A | Data | site_pending | `backend/tests/test_aigov_review.py::test_download_without_execution_stays_transferred_only` | Real catalog/grant exports and observation sources | site pending |
| 12B | UI | review | `backend/tests/test_api_aigov.py::test_artifact_present_alone_is_neither_download_nor_execution`, `frontend/src/test/aigov.test.tsx` | Gated by 12A/10A | local pass; gated |
| 12C | Detection | review | `backend/tests/test_api_aigov_history.py::test_module_removed_finding_text_survives_ai_queries_424_and_other_analyses_work` | Gated by 12B/09B; no exception import, approver UI in 14B | local pass; gated |
| 13A | Detection | site_pending | `backend/tests/test_frameworks_catalog.py::test_import_and_resolve_offline`, `backend/tests/test_frameworks_catalog.py::test_invalid_version_keeps_previous_active` | Real operator ATT&CK and ATLAS snapshots (ATLAS.yaml needs PyYAML, not supplied) | site pending |
| 13B | AI | site_pending | `backend/tests/test_frameworks_mapping_api.py::test_model_candidates_invented_revoked_and_unsupported_are_rejected`, `backend/tests/test_frameworks_mapping.py::test_local_model_download_alone_gets_no_label` | frameworks.json, real snapshots, approved detection.mapping route | site pending |
| 13C | UI | review | `backend/tests/test_frameworks_matrix_api.py::test_framework_import_adds_knowledge_only`, `backend/tests/test_frameworks_matrix_api.py::test_disconnected_or_disabled_connector_changes_availability_only` | Gated by 13B/15B | local pass; gated |
| 14A | ML | review | `backend/tests/test_graph_build.py::test_every_edge_has_a_time_range_sources_and_basis`, `backend/tests/test_graph_build.py::test_shared_device_flags_shared_and_never_joins_the_accounts` | Gated by 09A/10B | local pass; gated |
| 14B | UI | review | `backend/tests/test_graph_api.py::test_scope_is_never_widened`, `frontend/src/test/graph.test.tsx` | Gated by 14A/12B | local pass; gated |
| 15A | Core | review | `backend/tests/test_alerts_manual.py::test_manual_alert_preserves_author_and_reason_as_a_local_test_draft`, `backend/tests/test_alerts_manual.py::test_production_is_refused_by_default_even_when_requested` | Gated by 10A; production off (D-014) | local pass; gated |
| 15B | Detection | review | `backend/tests/test_rules_api.py::test_any_edit_creates_a_new_revision_and_invalidates_the_approval`, `backend/tests/test_rules_api.py::test_author_cannot_approve_and_analysts_lack_the_approve_permission` | Gated by 15A/08A; command rules cannot replay | local pass; gated |
| 15C | Core | review | `backend/tests/test_alerts_rollout.py::test_over_budget_pauses_only_the_affected_publisher_keeps_other_rules_and_jobs_and_warns_once`, `backend/tests/test_alerts_rollout.py::test_production_disabled_creates_zero_alerts_and_counts_suppressed_matches_without_a_backlog` | Gated by 15B/18B; owner authorization of production | local pass; gated |
| 15D | UI | review | `backend/tests/test_rules_editor.py::test_workflow_cycles_are_rejected_with_the_closing_edge`, `backend/tests/test_rules_editor.py::test_suggestion_is_stored_only_as_a_testable_draft_with_its_issues` | Gated by 15B/16A | local pass; gated |
| 16A | AI | review | `backend/tests/test_assistant_plans.py::test_extra_accounts_produce_a_scope_change_with_the_exact_delta_and_no_launch`, `backend/tests/test_assistant_plans.py::test_schema_has_no_query_text_and_extra_fields_fail_validation` | Gated by 07B/05B/10A; assistant.json limits | local pass; gated |
| 16B | UI | review | `backend/tests/test_assistant_conversation.py::test_answer_is_a_hypothesis_with_citations_mapped_to_event_refs`, `backend/tests/contract/test_isolation_release_gate.py::test_case_switch_never_carries_context`, `frontend/src/test/assistant.test.tsx` | Gated by 16A/10B/08C | local pass; gated |
| 17A | Core | review | `backend/tests/test_cases_preservation.py::test_after_source_expiry_preserved_and_unresolved_references_are_distinct`, `backend/tests/test_cases_manage.py::test_removing_a_member_blocks_every_case_bound_read_with_the_same_session`, `backend/tests/acceptance/test_acceptance_expired.py::test_evidence_shows_preserved_versus_unresolved` | Gated by 15A/10A | local pass; gated |
| 17B | UI | review | `backend/tests/test_reports_api.py::test_draft_has_every_section_with_totals_recomputed_from_components`, `backend/tests/test_reports_api.py::test_redacted_exports_never_reveal_excluded_values`, `backend/tests/acceptance/test_acceptance_expired.py::test_report_renders_unresolved_states_and_sign_off_needs_acknowledgement` | Gated by 17A/10B/13B | local pass; gated |
| 17C | UI | review | `backend/tests/test_reports_formats.py::test_an_unavailable_renderer_is_hidden_everywhere`, `backend/tests/test_reports_formats.py::test_every_format_is_deterministic_and_keys_round_trip` | Gated by 17B; not opened in real office software | local pass; gated |
| 18A | QA | site_pending | `backend/tests/test_evaluation_pilot.py::test_native_reconciliation_lists_every_difference_and_never_compares_a_gap_as_zero`, `backend/tests/test_evaluation_pilot.py::test_selection_summary_holds_counts_only_and_reports_underfill` | Not executed: no real sources (`pilot_procedure.md`) | site pending |
| 18B | QA | site_pending | `backend/tests/test_evaluation_replay.py::test_accuracy_and_precision_are_unknown_when_labels_are_missing`, `backend/tests/test_evaluation_replay.py::test_replay_evaluation_against_the_app_without_writes_or_labels_leaving` | Adjudicated cases and frozen revisions | site pending |
| 18C | ML | site_pending | `backend/tests/test_evaluation_compare.py::test_metrics_are_unknown_without_labels_or_windows`, `backend/tests/test_evaluation_compare.py::test_comparison_record_states_denominators_and_sample_only` | Approved configurations and held-out labels (`config_comparison.md`) | site pending |
| 19A | Performance | site_pending | `backend/tests/test_perf_report.py::test_real_tiny_run_reports_stage_metrics_limits_and_peaks`, `backend/tests/test_perf_report.py::test_stopped_run_reports_checkpoint_and_remaining_scope` | Short vs five-year windows on real sources | site pending |
| 19B | Performance | review | `backend/tests/test_perf_tuning.py::test_read_ahead_pages_equal_the_per_page_rescan`, `backend/tests/test_perf_tuning.py::test_aggregate_index_equals_the_scan` | Gated by 19A/09C; measured tuning on real sources | local pass; gated |
| 20A | Ops | site_pending | `backend/tests/test_security_failclosed.py::test_every_api_route_needs_a_session_except_the_open_list`, `backend/tests/test_security_failclosed.py::test_identity_headers_and_basic_auth_are_not_a_fallback` | Real host exercise; SQL Server CA; SQL drivers not in image | site pending |
| 20B | Ops | site_pending | `backend/tests/test_ops_backup.py::test_round_trip_restores_state_findings_config_and_never_archives_secrets`, `backend/tests/test_ops_backup.py::test_schema_guard_refuses_a_newer_database_unless_rollback_is_confirmed` | docker build --network none, save/load, compose upgrade, uid ownership, Windows host | site pending |
| 20C | QA | review | `backend/tests/contract/test_isolation_release_gate.py::test_other_case_gets_404_on_every_id_route_and_nothing_is_read`, `backend/tests/contract/test_isolation_release_gate.py::test_zz_raw_values_survive_expiry_only_in_preserved_excerpts` | Gated by 20A/16B/17A; memory isolation check at site | local pass; gated |
| 21A | QA | review | `backend/tests/acceptance/test_acceptance_matrix.py::test_release_matrix_is_consistent_with_tasks_and_progress`, `backend/tests/acceptance/test_acceptance_disconnected.py`, `backend/tests/acceptance/test_acceptance_expired.py`, `backend/tests/acceptance/test_acceptance_source_failure.py`, `backend/tests/acceptance/test_acceptance_low_disk.py`, `backend/tests/acceptance/test_acceptance_restart.py`, `backend/tests/acceptance/test_acceptance_concurrent.py` | Site checks 1-10 (`internal_validation_checklist.md`) pending; exceptions 21A-D1 to 21A-D3 fixed | local pass; gated |
| 21B | Lead | review | `backend/tests/test_ops_disable_modules.py`, `backend/tests/test_auth_accounts.py`, `backend/tests/test_jobs_rule_layers.py`, `backend/tests/test_frameworks_import_api.py`, `frontend/src/test/roles.test.tsx` | Gated by 21A and site acceptance; docs: `docs/ops/operator_guide.md`, `docs/ops/recovery_runbook.md`, `docs/ops/support_matrix.md`, `docs/review_guide.md`, `docs/residual_risks.md` | local pass; gated |
| 22A | Performance | site_pending | `backend/tests/test_perf_report.py::test_report_and_comparison_are_case_scoped` | Measured pilot up to the available population and 1-5 analysts at site | site pending |
| 22B | Core | blocked | - | No 22A measurement justifies PostgreSQL state, distributed leases or external workers | blocked |
| 22C | Lead | blocked | - | 21A site acceptance and a measured 22A report; owner decisions per expansion | blocked |
