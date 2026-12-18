# Internal pilot procedure (18A, 18B)

Site procedure for the real-data evaluation. **Procedure only.** Every input, output and piece of evidence stays in the approved intranet validation store (`internal_validation_checklist.md`, Storage). The repository may hold the record reference, a status per check, counts and dates. Nothing here is run with synthetic subjects, generated activity or invented incidents: if a real input is missing, the check is `unavailable` (D-008, D-011).

Both harnesses drive a **running deployment through its API** with an operator session. They refuse to read operator files from, or write records into, this checkout or any git working tree. They never call a model route and may write only through an allowlist (18A: selection, scope request, test-mode launch; 18B: rule replay). Every 18A run is a test run.

Local evidence (no site data): `cd backend && uv run pytest tests/test_evaluation_pilot.py tests/test_evaluation_replay.py`. Until the site record shows `pass`, 18A and 18B stay `site_pending`.

## Before the run

1. Start a new record (one per immutable configuration). Fill the header fields of `internal_validation_checklist.md`. The harness copies these keys from the configuration's `header` object and writes `pending` for any missing key: `reviewer`, `approval_reference`, `build_image_digest`, `build_git_commit`, `configuration_hash`, `source_scopes`, `retention_and_history`, `expected_exclusions`, `clock_offsets`, `model_route`, `budgets`, `dataset_eligibility`, `expected_result_ref`. It adds the application version and contract versions (`GET /version`), the SHA-256 of the configuration file, the run ids, the plan configuration hashes, the requested interval and the start and end times.
2. The reviewer sets the quality targets (burst threshold per day, analyst minutes per alert if not measured) **before** any run (checklist check 5).
3. Prepare the operator inputs in the store (never in this checkout):
   - subject lists for the baseline (one authorized subject) and the small list: opaque ids, one per line;
   - the authorized roster (`roster_id`), as-of date, eligibility filters and seed for the 30-person sample. If you omit the seed, the server draws one. Either way it is recorded, so the sample can be reproduced;
   - native counts from independent native queries, run separately from anything given to ARGUS or a model: `{"<step>": {"<source_id>": {"YYYY-MM-DD": count}}}`, per UTC day for the same subjects as the step. Keep the native query text in the store; never enter it into ARGUS;
   - marker strings: distinctive literal values known to appear in the source records of the authorized subjects, one per line. They are used to check that record content did not survive, and are never written to the record (hits are reported as `marker.<n>`).
4. Have the case, sources and budgets in place. Get the scope approved by a different person (05A), or set `scope_request` per step and have the approver act while the harness waits (`approval_timeout_seconds`).
5. Record source snapshots and permissions: the source ids, the read-only credential reference, the retention per source and the clock offsets go in the header. Source status (last success, last failure code) is collected per run.

## 18A: baseline, small list and eligible sample

Configuration (JSON, in the store):

```json
{"record_ref": "IVR-<site>-<n>", "header": {"reviewer": "...", "approval_reference": "..."},
 "case_id": "...", "source_ids": ["..."], "interval": {"start": "...Z", "end": "...Z"},
 "budgets": {"max_rows": 0, "max_queries_per_source": 0}, "analysis_mode": "survey",
 "steps": {
   "baseline":   {"method": "pasted", "subjects_file": "/store/.../one.txt", "scope_id": "..."},
   "small_list": {"method": "pasted", "subjects_file": "/store/.../list.txt", "roster_id": "...", "as_of": "YYYY-MM-DD",
                  "scope_request": {"purpose": "...", "valid_until": "...Z"}},
   "sample":     {"method": "random_sample", "roster_id": "...", "as_of": "YYYY-MM-DD", "sample_size": 30,
                  "seed": 0, "filters": {}, "scope_request": {"purpose": "...", "valid_until": "...Z"}}},
 "native_counts_file": "/store/.../native.json", "markers_file": "/store/.../markers.txt",
 "log_paths": ["/host/path/to/container/logs"], "scratch_dir": "/host/path/to/scratch",
 "db_path": "/host/path/to/state/argus.sqlite3", "approved_tables": [],
 "browser_storage_file": "/store/.../storage.json", "poll_seconds": 30}
```

The budget values above are placeholders. Use the site's operating budgets (P-007).

Run, on a host that can reach the API and read the mounted logs, scratch and state volumes (read-only):

```bash
python -m argus.evaluation.pilot --config /store/.../pilot.json --out /store/records \
  --base-url https://argus.internal --session-file /store/.../analyst.token \
  [--admin-session-file /store/.../admin.token] [--ca-bundle /path/ca.pem]
```

The session token is read from a file or `$ARGUS_SESSION_TOKEN`, never from the command line. The admin session (settings admin, D-013) is optional and is used only for the mounts listing. The harness writes `<record_ref>.pilot.json` and `.pilot.md` and never overwrites an earlier record.

For each step, the harness records the following:

| Item | Source | Checklist |
|---|---|---|
| Imported, unique, duplicates, resolved (roster), eligible, selected, exclusions by reason | 05B selection | 2 |
| Sample size, eligible count, shortage, `underfilled`, seed, roster id/version/rows | 05B random sample | 2 |
| `subjects_accounted`: the run names exactly the selected subjects; every unique input is eligible or counted under a reason | selection + plan | 2 |
| Completed, partial and failed subjects | `/investigations/{id}/subjects` | 2 |
| Days by state, events examined, first examined day, requested days and `missing_history_days` per source | `/timeline` | 1, 3 |
| Native reconciliation: compared days, equal, each difference with both counts, days ARGUS did not examine (never compared as zero), examined days without a native count | `/timeline` + native counts | 1 |
| Omitted subject-days and periods by cause (budget, source failure, retention, ...), unresolved identities by reason | 09C `/reconciliation` (`unavailable` if absent) | 1, 3 |
| Budgets: original, current, revisions, rows, tokens and model requests spent, per-source spend | `/budgets` | 7 |
| Limits against measured actuals, stopped-with-checkpoint, throughput | 19A `/performance` (`unavailable` if absent) | 7 |
| Source status: state, last success, last failure code | `/coverage` | 3 |

The post-cleanup inspection (checklist 8) runs after all three steps:

| Item | How | Status rule |
|---|---|---|
| Run scratch | `/investigations/{id}/cleanup` per run | `pass` when every run's scratch is absent |
| Scratch mount | Entries in `scratch_dir` other than still-active runs | `fail` on any unexpected entry |
| Logs | `log_paths` scanned for markers and the hygiene secret/PII rules (counts per file and rule) | `fail` on a marker hit. Other pattern hits stay `pending` for the reviewer |
| Database | `db_path` opened read-only, every text value scanned; tables in `approved_tables` (e.g. preserved excerpts) may hold markers | `fail` on a marker outside approved tables |
| Browser storage | Manual. After logout, in the analyst's browser DevTools for the ARGUS origin, export `{"localStorage": {...}, "sessionStorage": {...}, "indexedDB": [names], "cacheStorage": [names]}` to `browser_storage_file` in the store | `fail` on anything outside the 02C allowlist (`argus.nav.collapsed`, `argus.newInvestigation.mode`, `argus.theme` with their enumerated values) |
| Mounts | `GET /settings/diagnostics` (admin) lists each mount and its access. On the host, also check `docker inspect` for any mount not in the deployment guide, and that the imports mount is read-only | always `pending` until the reviewer confirms |

The record also covers gateway and development capture (checklist 8). Inspect the proxy/gateway logs with the same markers file (add the paths to `log_paths`). Confirm that development memory capture is off for this session (`AGENTS.md`, Memory isolation).

Statuses: the harness sets `1_single_subject`, `2_pilot_list`, `3_coverage`, `7_resource_use` and `8_cleanup` and an `aggregate`. A difference against native counts keeps check 1 `pending` until the reviewer writes its explanation in the record. Check 3 is always `pending` until the reviewer confirms that the UI and the report mark every incomplete analysis. Unset limits or unmeasured actuals keep check 7 `pending`. The aggregate is never `pass` while any check is open.

## 18B: replay of adjudicated cases

Inputs (JSON, in the store; see `backend/src/argus/evaluation/replay_eval.py` for the schema): the evaluation reference, the frozen revisions (`rule_id`, `revision`, `revision_hash`) and the adjudicated cases. Each case has an internal case reference, an adjudication reference, `approved`, `label` (`positive`, `negative` or null), the adjudicated periods and the ARGUS run ids that cover it. Add `min_forecast_days`, plus the reviewer's `burst_threshold_per_day` and optional `minutes_per_alert`, set before the run.

```bash
python -m argus.evaluation.replay_eval --cases /store/.../cases.json --out /store/records \
  --base-url https://argus.internal --session-file /store/.../analyst.token
```

1. **Frozen revisions.** Each revision's stored hash must equal the given hash, before and after replay. Otherwise the revision is `refused` and not evaluated.
2. **Test mode.** Each approved case is replayed over its own runs (15B replay: counts per day, no alert created, no source read). Cases with `approved: false` are counted, not replayed.
3. **Shadow mode.** The harness reads the revision's shadow results: per case, the runs shadow-evaluated (at run completion while the revision was approved for shadow) and their would-be alerts, plus the deployment-wide shadow day counts. Runs that were never shadowed are counted as `runs_missing`.
4. **Metrics.** These are computed locally after replay. Labels never leave the process.
   - *Alert bursts*: examined days, days with alerts, maximum per day and days above the reviewer's threshold (null when no threshold was set).
   - *Analyst burden*: would-be alerts × minutes per alert (ARGUS measured or configured minutes, else the operator's value). `unknown` when neither exists.
   - *Evidence accuracy*: matches on days inside adjudicated periods of positive cases, over all matches of labeled cases. Resolution is one UTC day.
   - *Temporal precision*: per adjudicated period, the distance in days to the nearest would-be alert day (0 inside), periods missed, alert days inside periods over all alert days, missed known incidents and false-positive alert days.
   - Unlabeled cases, positive cases without periods and cases whose runs lack replay inputs are excluded and counted. With none left, the metric is `unknown`.
5. **No production writes.** The harness refuses to run unless `GET /alerts/publication` reports production publication off. It compares the alert totals (all and production) and the case count before and after, and records `pass` only if nothing changed. It sends no notification or page. The only bodies it sends are `{"job_ids", "min_forecast_days"}`.

Record in the internal record: the evaluation reference, the label counts, the metric values and their bases, the per-case counts and the production-write status. 18C (held-out comparison) builds on these records.

## What stays site-only

Every execution step above: real sources, real subjects, the roster, native counts, adjudicated cases, markers, host log/scratch/state inspection, the browser check and the reviewer's sign-off. Locally, only the harness logic is tested, with structural fixtures.
