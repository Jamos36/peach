# ARGUS | Internal validation checklist

Operationalizes `VALIDATION.md`. This file is the **procedure only**. The completed record, and every piece of evidence behind it, stays inside the approved intranet environment. Never copy record contents, workplace data, credentials, prompts containing evidence or query results into this repository, development memory, commits or handoff notes. The repository may hold only counts and internal report references (for example `IVR-<site>-<n>`).

Owner roles are ARGUS agent roles (`DECISIONS.md` D-010). Human sign-off owners are an open site decision; each record names the human reviewer and approval reference in its header.

## Record header

One record per immutable configuration. A changed build, configuration, model route, prompt revision or framework snapshot starts a new record.

| Field | Content |
|---|---|
| Build | Image digest and git commit |
| Configuration hash | Hash of the effective, secret-free configuration |
| Run ID | ARGUS job/run identifier |
| Reviewer | Human reviewer (site-assigned) |
| Approval reference | Internal authorization reference for this run |
| Time | UTC start and end |
| Source scopes | Authorized sources, indexes or tables, and subject scope |
| Current retention / historical access | Retention per source; visible history versus the requested five years |
| Expected exclusions | Sources, fields or subjects deliberately out of scope |
| Clock offsets | Measured offset per source |
| Model route | Route, policy, prompt revision, framework snapshots, model logging and retention |
| Budgets | Memory, disk, queries, tokens, concurrency, runtime and alert budgets in force |
| Dataset eligibility | Eligibility and sampling basis |
| Expected result | From independent native queries or adjudicated history, recorded separately from any AI input |

## Recording rules

- Every check gets exactly one status: `pass`, `fail`, `unavailable` (cannot be run in this environment, with reason) or `pending` (not yet run), plus an owner role, a human reviewer and a follow-up item for anything not `pass`.
- No aggregate pass while any mandatory check is `fail`, `unavailable` or `pending`.
- Unknown stays unknown: do not estimate missing denominators, counts or labels.
- No fabricated histories, synthetic populations or substitute monitoring services to make a check runnable. If a real input is missing the check is `unavailable`.
- In `progress.json` a task that depends on these checks is `site_pending` until the record shows `pass`; its evidence field cites the internal record reference only.

## Storage

| Item | Location |
|---|---|
| Completed record and evidence | Approved intranet validation store (site-designated), access-controlled to the reviewer and owners |
| Native query text and results used for expected results | Same store, kept separate from anything given to the AI |
| Screenshots, exports, logs | Same store; never in this repo or development memory |
| What may enter this repo | Record reference, status per check, counts, dates |

## Checks

| # | Check | Procedure | Evidence to record (counts and internal refs only) | Release condition | Owner role |
|---|---|---|---|---|---|
| 1 | Single subject | Run one authorized subject over a bounded window. Run the equivalent native query independently. Reconcile. | Native source count; accepted, rejected, excluded and repeated records; gap intervals; reference to native query in store | Every discrepancy explained | QA (Sentinel) with Data (Tributary) |
| 2 | Pilot list | Import the authorized pilot list and run it to completion. | Imported, unique, resolved, eligible, completed, partial and failed subject counts | No unauthorized widening; no silently lost subjects | QA with Data |
| 3 | Coverage | Inspect per-stage accounting for the run. | Available intervals per source; rows processed per stage; size of the LLM subset; denominators that are unknown | All incomplete analyses visibly marked in UI and report | QA with ML (Gauss) |
| 4 | Evidence | For a sample of findings, recompute timestamps, counts and context from source; open each cited event. | Number checked; number recomputed exactly; number with unavailable cited events; reference to adjudication notes | No unsupported assertion presented as verified | QA with AI (Delphi) |
| 5 | Quality | Reviewer sets targets **before** the run. Compare ranked windows with adjudicated history. | Relevant windows in top K; known incidents missed; duration overlap; analyst minutes; false positives; label coverage | Targets met; unlabeled metrics recorded as unknown | QA with reviewer |
| 6 | Failure | Disconnect a permitted test integration, stop the worker, cancel, recover and repeat one window. | Each step's resulting job state; duplicate finding count; cross-case access attempts; any false completion | No duplicate finding, cross-case leak or false completion | QA with Core (Keel) |
| 7 | Resource use | Measure during the run. | Peak RSS; peak scratch; total bytes read; data-source latency; tokens; runtime; versus configured ceilings | Within ceilings, or paused with a checkpoint | Performance (Tachyon) |
| 8 | Cleanup | After completion, cancellation and recovery, inspect scratch, database, logs, browser storage, gateway and development capture. Run the isolation release gate on the same build and the memory isolation check (`isolation_release_gate.md`). | Files remaining in scratch; tables/rows outside approved records and metadata; log lines containing payloads (count); dev-memory capture state; gate counts and open `20C-D` ids | Only approved records and metadata remain; gate `pass` (a failed gate blocks release) | QA with Ops (Forge) |
| 9 | Publication | Attempt to publish test, unapproved, changed and over-budget versions through each entry point (UI, API, assistant, scheduled job). | Attempts per entry point; notices, cases or alerts created (expected 0) | Zero unauthorized notices, cases or alerts | QA with Core |
| 10 | Deployment | Rebuild with supplied packages only; restore prior compatible image and data. | Build log reference; package source check; rollback outcome; finding and permission counts before and after | Rollback preserves authorized findings and permissions | Ops (Forge) |

## Public contract checks

These run in any checkout, CI and the image build, with no workplace data, credentials or network access.

| Check | Command | Covers |
|---|---|---|
| Checkout hygiene (00C) | `cd backend && uv run pytest tests/contract` or `python -m argus.evaluation.hygiene <repo-root>` | Fails on credentials and key files, workplace-style data files (csv, jsonl, parquet, xlsx, sqlite/db/duckdb, pcap, evtx, log), personal data patterns (email, phone, SSN, non-documentation IPv4), development session memory (claude-mem stores, `.claude/settings.local.json`, transcripts), `.env` files, live query artifacts (`*.har`, saved query results/responses) and synthetic population generators (faker/mimesis imports or dependencies). Findings print `path:line:rule`, never the matched value. |
| Unit and contract tests | `cd backend && uv run pytest` | Schema, parser, quota, state-machine and API contract checks with non-personal structural fixtures built inline (`AGENTS.md`). |
| Isolation release gate (20C) | `cd backend && uv run pytest tests/contract/test_isolation_release_gate.py -rxX` and `cd frontend && npm test` | Release-blocking: cross-case 404 on every id route, injected instructions in evidence, no external model call without an approved route, no-store and browser storage, raw values only in preserved excerpts after expiry, analyst isolation, audit minimization, memory tooling. `pass` only with 0 failed, 0 xpassed and no open `20C-D` xfail, plus the memory isolation check. Procedure: [`isolation_release_gate.md`](isolation_release_gate.md). |
| Integrated acceptance (21A) | `cd backend && uv run pytest tests/acceptance -rxX` and `python deploy/tools/acceptance_matrix.py` | Real app, runners and worker over a tmp structural export: model provider down, source disconnected mid-run, expired references, source failure mid-window, low disk, restart and concurrent analysts; matrix consistency with `tasks.json`/`progress.json`. Local evidence for check 6 (failure) and parts of 3, 4, 7 and 8; never a substitute for them. Results and exceptions: [`release_acceptance.md`](release_acceptance.md). |
| Lint | `cd backend && uv run ruff check src tests` | Static checks. |

False positives go in `backend/tests/contract/allowlist.txt` as `path:rule:reason`, reviewed by the lead. Never allowlist real data or credentials; remove them and rotate.

**Internal-only** (never run from or recorded in the public checkout): checks 1 to 10 above, anything needing a real authorized source, an internal model route, the target Docker host or owner approval. Locally they can only reach `site_pending`.
