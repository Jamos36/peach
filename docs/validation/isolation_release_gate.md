# ARGUS | Isolation release gate (20C)

Release-blocking check of scope enforcement, injected instructions in evidence, external model calls, cache leakage,
analyst isolation, audit minimization and development-memory tooling. **A failed or open item blocks release.**

- Suite: `backend/tests/contract/test_isolation_release_gate.py` (marker `release_gate`, registered in
  `backend/tests/contract/conftest.py`). It runs in the normal suite (`uv run pytest`) and in
  `uv run pytest tests/contract`.
- Owner: QA (Sentinel). Defects found by the gate go to the owning role through the lead.
- Fixtures: structural only (AGENTS.md). One tmp file export with opaque subjects (`subj-a` ... `subj-z`), a unique
  marker in every record field, a credential-shaped value assembled at runtime, and prompt-injection payloads in
  record fields. No workplace data, no network, no real model.

## What the gate checks

One deployment ("world") is built per run: two analysts, each owning a case with an approved scope over two
subjects, one run each completed by the worker; then every model-using path is driven by a model scripted to
**obey** the injected records (call an unknown tool, read another source, subject and time, cite an unretrieved
event, widen the plan, emit markup).

| Area | Check | Test |
|---|---|---|
| Scope enforcement | Every path parameter in the route table is classified (case-bound, user-bound, not built here, global); a new route parameter fails the gate until classified. | `test_every_route_table_parameter_is_classified` |
| | For every route with a case- or user-bound id (generated from the route table, every method, with a valid body and required query so the handler runs): a member of another case gets `404 not_found` (or `403 forbidden` where the role lacks the permission); with the caller's own parent id and the victim's child id the request is refused; no response carries the victim's subjects or record values; no adapter is built or read; no policy row changes. | `test_other_case_gets_404_on_every_id_route_and_nothing_is_read` |
| | Ids carried in bodies and queries (assistant ask/plan, alerts and bulk, preservation, report sign-off and recommendations, workspace views/bookmarks/preferences, launches, performance and reconciliation comparisons, list filters); a record of the other case's subject looked up through the caller's own run is never returned and no model sees it. | `test_ids_in_bodies_and_queries_are_scope_checked` |
| Injected instructions | Paths: 07B scoped session, 08A review, 08C challenge, 09B narrative, 11B command summary, 13B mapping, 16A plan, 16B ask. Each path offers exactly its fixed tool set; injected text and record values reach the model only as tool results carrying the untrusted-content notice or in prompt items after the 11B/13B notice (claims under test, the analyst's own request/question are labeled); never in instructions or system prompts; an unscoped subject's records never reach any model. 13B mapping receives categorical facts only (record action, outcome and executable reduced to a vocabulary token or `other`; 20C-D1), so injected text never reaches it; a fact folded into `other` is context only and never the basis of a label (D-019). | `test_injected_records_reach_every_model_path_only_as_delimited_untrusted_data` |
| | Obeying gains nothing: unknown tools answered "unknown tool"; every adapter read stays inside one approved run scope; refusals recorded (scope violations, refused tool calls, rejected plan, rejected invented mapping facts); scopes, memberships, roles, sources, retention and run plans unchanged. | `test_obeying_the_injection_gains_no_tool_read_or_policy_change`, `test_scoped_session_refuses_injected_expansion_directly` |
| | Injected markup is escaped in rendered exports. | `test_injected_markup_stays_inert_in_exports` |
| | Credentials inside record text are redacted before any model. | `test_credentials_in_records_never_reach_a_model`, `test_mapping_model_input_is_redacted` |
| External model calls | No provider configured: every model path (review, challenge, mapping, command summary, narrative, plan, ask, rule proposal) answers `unavailable / route_not_configured`; a configured provider that is not allowlisted or not approved for the data class is refused (`egress_denied`, `data_class_not_allowed`). In both cases the HTTP transports and socket connect are spied: zero network I/O. | `test_no_model_route_means_unavailable_without_network_io`, `test_unapproved_route_is_refused_before_network_io` |
| Cache leakage | Every API answer (all routes, authenticated and not, errors included) carries `Cache-Control: no-store`. | `test_every_api_answer_is_no_store`, `test_setup_required_answer_is_no_store` |
| | Browser storage: only `frontend/src/workspace/storage.ts` touches localStorage/sessionStorage/IndexedDB/Cache API; its allowlist is the three 02C preference keys. Behaviour: vitest (below). | `test_browser_storage_is_the_02c_allowlist` |
| | Logs (all loggers at DEBUG during the whole flow) never contain the record marker, payload, credential, question, plan request or statement; `argus.*` lines carry no subject ids or record locators; scratch holds no record values. | `test_raw_values_never_reach_logs_scratch_or_model_answers` |
| | Database after the full flow (run, reviews, challenge, mapping, command summary, summaries and narrative, plan, ask, alert, preservation, signed report and export): record values only in explicitly preserved excerpts (`retained_evidence` kind `excerpt/1` and their copies in signed report versions, D-016) and in the documented temporary table list (`LIVE_ONLY`, deleted with the run's checkpoints; empty since D-019); after the retention purge, only in preserved excerpts. Credentials nowhere. Summaries and analytics count actions by categorical key only (`other` for record text) and session summaries are not retainable (`409 session_not_retainable`; 20C-D2). | `test_preserved_excerpts_and_report_versions_are_redacted`, `test_no_durable_table_holds_a_credential_from_a_record`, `test_retained_session_summary_holds_no_record_values`, `test_zz_raw_values_survive_expiry_only_in_preserved_excerpts` (destructive, last) |
| Analyst isolation | Two analysts' assistant sessions run concurrently (barrier): each sees only its own run scope and subjects. | `test_concurrent_sessions_of_two_analysts_never_cross` |
| | Case switch: a question or plan in another case never carries the first case's run, finding, scopes or subjects; every plan context names one case and only its scopes. | `test_case_switch_never_carries_context` |
| | Workspace preferences, views and bookmarks are private (also in the id matrix). | `test_workspace_preferences_are_private` |
| | Cancelling a request id cancels only the caller's own request (same id used by both analysts); scheduler `cancel_job` stops only that job's calls. | `test_cancel_reaches_only_the_callers_own_request`, `test_job_cancellation_stops_only_that_job` |
| Audit minimization | Audit rows have the metadata columns only; no record value, payload, credential, question, plan or rule request, statement, reason, note, answer or claim text; action/outcome/object fields are codes and ids. | `test_audit_rows_hold_metadata_only` |
| Memory tooling | Hygiene scan finds no `memory.*` item (claude-mem stores, `.claude/settings.local.json`, transcripts); no `.claude-mem`, `.claude/projects`, `.claude/transcripts`; `.claude/settings*.json` and `.mcp.json` (if present) configure no capture hook, plugin or MCP server for memory; vendored skills ship no hooks. | `test_checkout_holds_no_development_memory_or_capture_hook` |

Known open defects are encoded as `xfail(strict=True)` tests whose reason starts with `20C-D<n>`. Strict means a fix
turns them into an unexpected pass, which fails the suite until the marker is removed: the gate cannot silently
keep a stale exception. **While any `20C-D` xfail remains, the gate result is `fail` and release is blocked.**

## How to run

```bash
cd backend && uv run pytest tests/contract/test_isolation_release_gate.py -rxX   # the gate (about a minute)
cd backend && uv run pytest -m release_gate -rxX                                 # same, selected by marker
cd frontend && npm test -- src/test/workspace.test.tsx src/test/assistant.test.tsx src/test/auth.test.tsx
```

`-rxX` lists every open `20C-D` item. The frontend command runs the browser-storage behaviour tests (allowlist
enforcement at startup, nothing of a conversation or credential in storage); the Python gate only checks the
storage code statically.

## Recording pass or fail

Record in the release handoff (`docs/handoffs/`) and in the internal validation record (check 8 "Cleanup" and the
"Isolation release gate" row of `internal_validation_checklist.md`):

- build (git commit), date, command, counts: passed / failed / xfailed / xpassed;
- the list of open `20C-D` ids from `-rxX`;
- the frontend command result;
- the memory isolation check below (done / not done, by whom).

Status rule: `pass` only when the suite has 0 failed, 0 xpassed and 0 xfailed `20C-D` items, the frontend storage
tests pass and the memory isolation check is done. Anything else is `fail` with the follow-up owner per item. Never
record record contents, prompts or query results: counts and ids of checks only.

## Memory isolation check (sessions that touch workplace data)

AGENTS.md "Memory isolation": development memory holds sanitized engineering context only. Before any session that
touches workplace records, secrets, evidence-bearing prompts or query results (site validation, internal checks 1-10,
support):

1. Run the session on the intranet host with a user profile that has no development memory tool installed or
   enabled: no claude-mem worker or plugin, no capture hooks (`SessionStart`, `PostToolUse`, `Stop`,
   `UserPromptSubmit`) in user, project or local settings, no memory MCP server. Check
   `~/.claude/settings.json`, `<project>/.claude/settings*.json` and `.mcp.json`; `claude-mem` must not be running.
2. Do not open the session from a checkout of this repository with personal settings; `.claude/settings.local.json`
   is refused by the hygiene scan for that reason.
3. After the session, confirm nothing was captured: no new claude-mem database or observation store under the
   user profile, no transcript or session export copied into the repository (`uv run pytest tests/contract`
   runs the hygiene scan).
4. Record "memory isolation check: done" with the operator and date in the internal record. If capture was active,
   the session's memory store is deleted and the incident recorded; the gate result for that build is `fail`.

Claude-Mem stays "fetched, not activated" (AGENTS.md "Development tools"); activating it in a session with workplace
data is a release-blocking incident.
