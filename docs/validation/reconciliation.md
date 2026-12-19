# Reconciliation: multi-source coverage and aggregate-first versus detailed (09C)

Acceptance: list differences by source, budget, attribution and missing fields; report omitted periods and
unresolved identities before sign-off.

Local evidence: `cd backend && uv run pytest tests/test_evaluation_reconcile.py` (real planned runs over tmp file
exports through a real worker, survey and exhaustive modes) and `cd frontend && npx vitest run src/test/reports.test.tsx`.
**These are local checks only. Reconciliation against a real source is `site_pending` until the procedure below
passes at the site.**

## What is reconciled

Implementation: `backend/src/argus/evaluation/reconcile.py`. Everything comes from durable run state (checkpoints and
their counts, per-subject coverage, `window_gaps`, job state, budget usage); no source is contacted.

- **Cells.** One per source x subject x UTC day of the plan interval. A cell is examined (with its measured count) only
  when committed windows cover the whole day and all examined the subject. Otherwise it is omitted with a cause:
  `budget`, `source_failure`, `unauthorized`, `missing_fields`, `attribution`, `timezone_boundary`, `truncation`,
  `retention`, `run_stopped`, `pending` or `unknown`. A cause is never guessed: `unknown` when the record does not
  determine it.
- **Run reconciliation** (`GET /api/v1/investigations/{job_id}/reconciliation`): per source, examined and omitted
  subject-days by cause, events, rows rejected by the source, invalid rows, queries and transfer bytes spent against
  their limits; omitted periods per source and complete gaps (days no source examined: `source_id: null`, with each
  source's cause); overlaps (subject-days examined by two or more sources); unresolved identities; and, for windows
  that had both an aggregate count and a detailed scan in the same run, the windows where they differ and why.
- **Comparison** (`GET /api/v1/reconciliation/compare?a=<job>&b=<job>&limit=500`): two runs of the same case with
  the same subjects, sources and interval (budgets and analysis modes may differ). Differing scopes are refused with
  409 `scope_mismatch` listing the differing fields; different cases 409 `different_cases`; expired run data 409
  `run_data_expired`. Per cell: `count_mismatch` (both examined, counts differ: `snapshot_change` when both days
  have recorded source snapshot markers that differ, else `unknown`), `omitted_in_a` / `omitted_in_b` (the omitted
  side's cause) or `omitted_in_both`. Totals by cause, kind and source; the difference list is bounded by `limit`
  (`truncated` and `differences_total` say so).
- **Unresolved identities** are resolved at reconciliation time against the current identity directory for the
  plan's subjects, sources and interval: aliases excluded by reason (`shared_account`, `ambiguous`,
  `outside_effective_dates`, `conflicting_authorities`) and subject periods without a usable alias
  (`alias_unresolved`, `no_alias_in_namespace`, `subject_not_in_directory`). Direct-identity sources are
  `not_applicable`; a directory source without a directory is `unknown`. Subject-days marked by rows without a
  subject or outside the approved subjects are counted separately (`row_attribution`).
- **Before sign-off.** Each run block of the report model carries a `reconciliation` summary (counts and periods, no
  subject values). When any run has omitted subject-days, unresolved identities or unknown/expired coverage, sign-off
  requires `reconciliation_acknowledged: true` (409 `reconciliation_unacknowledged` otherwise); the signed version
  records it. The report panel lists the summary and asks for the acknowledgement.

Runners record why windows stayed uncommitted in `window_gaps` (migration 0029): per-source budget exhaustion (with
the budget name) and source failures (with the failure code). A job stopped by its row budget (`budget_exhausted`)
classifies its uncommitted days as budget too. Runs from before 0029 show such days as `unknown`.

Known limits (local):

- File exports attribute a rejected row to its UTC day when its timestamp still parses, so only that day is
  `missing_fields`; a row whose timestamp cannot be read (unknown day) is still reported to every detailed day
  of that source. Days outside a file export's declared covered period (`outside_export_period`) are classified
  `retention`.
- Snapshot markers are compared only when each run has a single window for the day (split days are `unknown`).
- Identity results reflect the directory now, not at run time.

## Site procedure (counts only, internal record)

Run with the site's read-only credentials over an authorized test scope (subjects held by the site, never recorded
here). Record dates, source ids, run ids, counts, causes and codes only, in `internal_validation_checklist.md`.
No record values, queries with values or screenshots of records.

1. **Identical windows.** For one approved scope (two or more sources, at least 5 UTC days, at least 3 subjects),
   launch a survey run and an exhaustive run with the same subjects, sources and interval, without budgets.
   `GET /reconciliation/compare?a=<survey>&b=<exhaustive>`: expect `matched == compared`. Record compared,
   matched, `by_cause` and per-source `events_a`/`events_b`. Any `count_mismatch` must be explained
   (`snapshot_change` for late data; anything `unknown` is investigated with the source owner and recorded as an
   exception).
2. **Budget.** Repeat the exhaustive run with `max_queries_per_source` below the planned need. Expect the stopped
   days as `omitted_in_b` with cause `budget` and code `queries`, the run `partial`, and the same days in the run
   reconciliation's `omitted_periods`. Resume with a revised budget: the budget gaps close and the comparison
   matches again.
3. **Missing fields.** On a test export/view where a required mapped field is empty for some rows, expect
   `missing_fields` for the detailed run and `rows_rejected > 0` in its source summary; compare with the source
   owner's count of rows lacking the field.
4. **Attribution.** For a directory-identity source, compare `unresolved_identities.by_reason` with the directory
   owner's report for the same subjects and interval (shared, ambiguous and expired aliases).
5. **Multi-source gaps.** With one source disconnected for part of the interval, expect its days as
   `source_failure` and, where no other source examined them, complete gaps (`source_id: null`).
6. **Sign-off.** Preview the case report for these runs: the reconciliation lists the same omitted periods and
   unresolved identity counts; sign-off is refused until acknowledged.

Record per step: pass/fail, the compared counts and causes, and any explicit exception.
