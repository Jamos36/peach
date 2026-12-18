# Coverage conformance across connectors (04D)

Acceptance: a disconnected source stays visible with its last successful date and the analyses that depend on
it; no failed interval appears as zero activity.

Local evidence: `cd backend && uv run pytest tests/contract/test_coverage_conformance.py tests/contract/test_source_status.py`.
Every connector runs as its real adapter over the fake its unit tests use (tmp CSV export, `httpx.MockTransport`
fakes of the Elasticsearch, Splunk and REST APIs, an SQLite stand-in for a DB-API driver) through the planned
runner (04B) on a real worker, then the coverage API. **These are local checks only. No connector is verified
until the site procedure below passes against the real source (`site_pending`).**

## The invariant

For every adapter and scenario: a window that was not fully examined (`failed`, `unauthorized`, `truncated`,
`unknown`, `absent`) has a null count in the day features (`events`, `unique_resources`) and in
`GET /api/v1/investigations/{id}/coverage` (`events`). Failed and unauthorized windows are not committed: they
are listed `not_committed` and a resume retries them. Incomplete committed windows carry `events: null`, the
accepted rows as `events_observed` (a lower bound) and a `reason` when known (`before_retention`).

## Matrix

S = supported and asserted. U = documented unknown (strict xfail: the test fails today for the stated reason,
and passes the day the gap is closed, which then forces the matrix to be updated).

| Scenario | file_export | elastic | splunk | sql | rest |
|---|---|---|---|---|---|
| Retention boundary: days before the source's history are `absent` (`before_retention`), never zero | U: an export's first row is not a retention boundary; the export's covered period is not declared | S: `min` aggregation of the timestamp field over the configured indices | U: needs a metadata or `tstats` search outside the approved template | S: `MIN(ts)` over the approved view | U: no retention endpoint or declared retention in the connector definition |
| Permission gap: never zero, source listed as disconnected | S: export unreadable at staging (job fails, `PermissionError` recorded) or reading (`read_failed`, window failed) | S | S | S | S |
| Permission gap reported as `unauthorized` | U: reported as failed | S: HTTP 401/403 | S: HTTP 401/403 | U: drivers raise a generic exception; adapter keeps the class name only (`query_failed`) | S: HTTP 401/403 (fixed in 04D: was `failed`) |
| Late arrival in a committed window | S: snapshot marker changes, window recomputed, labeled `changed` | U by design: snapshot unknown, stale count kept, labeled `unknown` and listed in the run note | U by design: as elastic | S: marker (count, min/max key, max ts) changes, recomputed | U by design: as elastic |
| Schema drift, record level (required mapped field missing or emptied): rejected and counted by reason, window `unknown` (`source_rejected_rows`), never zero | S: `missing_required` (per reason in `account()`) | S: `rows_rejected` notice with reasons | S: as elastic | S: NULL in a required column | S |
| Schema drift, filter field (subject field renamed at the source): never examined zero | S: header lacks a mapped column, file rejected (`mapping_column_missing`) | U: the native query matches nothing (examined zero); no mapping validator (field caps) | U: the search matches nothing (examined zero); no mapping validator | S: query fails (`query_failed`); `check_view` and the health test report the missing column | S: the API still filters by its parameters; renamed response field makes records unmappable (rejected) |
| Outage mid-stream: page coverage `failed` | S, cursor not resumable (staged copy gone; the run re-stages on resume) | S, resumable cursor | S, resumable cursor | S, resumable cursor | S, resumable cursor |
| Outage mid-run: failed windows are gaps, the resume retries only them, status disconnected then connected | S | S | S | S | S |

How each adapter detects the scenario:

- **Retention.** The optional adapter method `retention_floor(request)` (`argus.pipeline.runner.SupportsRetentionFloor`)
  returns the earliest record timestamp the source still holds for the source and tenant, regardless of subjects:
  one aggregate value, no record values. The planner calls it once per attempt as a budgeted source call; plan parts
  before it are committed as `absent` without querying the source and the run ends `partial` with
  "N periods before the source's retention floor". A failed floor call is unknown retention (nothing marked absent)
  and a recorded contact failure. Adapters without the method may set `SourceCapabilities.retention_start`.
  The floor is exact (not rounded to a day): the part of the floor's day before it is absent too.
- **Permission.** HTTP adapters map 401/403 to `SourceError("unauthorized")` and `unauthorized` coverage. SQL and
  file export cannot distinguish a denial from other failures: `failed`, never zero.
- **Late arrivals.** 04B snapshot markers (`snapshot(request)`), verified for every committed window on each attempt.
- **Schema drift.** Record mapping (`RecordMapper`) rejects records with missing required, timestamp or subject
  fields and counts them by reason; the runner turns any rejected row into `unknown` for the window. Mapped
  fields that matter for drift detection should be listed in `FieldMapping.required`.
- **Outages.** Transport errors and timeouts become `failed` coverage or an exception; either way the window is a
  gap, not committed, and resumable.

## Source status

`source_status` (migration 0011) keeps, per configured source, the last success and last failure (code, time,
via `health_test` or `pipeline`). Writers: `POST /api/v1/sources/{id}/test` and the pipeline (every window
outcome, aggregate call, retention floor call and binder failure). A failure never clears the last success.

- `GET /api/v1/sources/status` (analysts, `investigations.read`): every configured source with `state`
  (`connected`, `disconnected`, `unavailable` when its module is not available, `not_contacted`),
  `last_success_at`, `last_failure_at`, `last_failure_code`, `affected_analyses` (the source module's analyses
  and those of modules requiring its capabilities) and unfinished `investigations` using it in the caller's cases.
  Ids, kinds and names only.
- `GET /api/v1/investigations/{id}/coverage` adds `sources` (the same status for the plan's sources).
- `GET /api/v1/settings/sources` adds `contact` per source; the Sources setup page shows it as "Last contact".

## Site validation (counts only, per real connector)

Run with the site's read-only credential against an authorized test subject (`subj-*` style reference held by
the site, never recorded here). Record counts, codes, dates and internal report references only; no record
values, queries with values, or screenshots of records. Each step names what to compare.

Common to every connector:

1. **Healthy baseline.** Test the connection, launch a 3-day test run (deep mode) for one authorized subject.
   Compare each day's `events` in the coverage API with the native count for the same subject and UTC day.
   Source status: `connected`, `last_success_at` set.
2. **Outage.** Block the source (firewall rule, stop the test endpoint or revoke network access) while a run is
   between windows. Expect: remaining days `not_committed`, `events: null`, run `partial`, source
   `disconnected` with a failure code and the previous `last_success_at`, the run listed under `investigations`.
   Restore and resume: only the gaps are re-queried; counts match native counts.
3. **Permission gap.** Use a credential without read access to the index, view, search or file (site test
   account). Expect no committed windows, `events: null`, failure code `unauthorized` (Elasticsearch, Splunk,
   REST) or `query_failed` / `read_failed` / `PermissionError` (SQL, file export).
4. **Late arrival.** Re-run an already committed day after the source has ingested late records for it (or
   choose a day still receiving data). SQL and file export: the day is recomputed and labeled changed; others:
   labeled snapshot unknown in the run note. Compare the final count with the native count.
5. **Schema drift.** On a test view/index/export with a required mapped field removed or renamed in some
   records: expect `source_rejected` > 0 and the day `incomplete` with `events: null`. For a renamed subject
   field, SQL must fail the health test (`degraded`, missing column) and the run (`query_failed`).

Per connector:

- **SQL.** Compare `MIN(timestamp)` of the approved view (native client, read-only) with the floor implied by
  the run note; days before it must be `incomplete` / `before_retention`. Run `check_view` (connection test)
  after any view change before re-approving the mapping.
- **Elasticsearch / OpenSearch.** Compare the oldest retained index (ILM / ISM policy) and a native `min`
  aggregation with the run's floor. Because a renamed subject field is read as zero, compare the mapping with
  `GET <index>/_field_caps?fields=<subject>,<timestamp>` before each approval and after index template changes.
- **Splunk.** Retention is unknown to ARGUS: record the index's `frozenTimePeriodInSecs` and earliest event
  (`| metadata`, run natively by the site) and do not request days before it, or treat them as unverified.
  Check the subject and timestamp fields with a native `fieldsummary` before approving the mapping.
- **REST.** Record the API's documented retention and earliest available date; do not request earlier days or
  treat them as unverified. Confirm a 401/403 answer for a revoked credential.
- **File export.** Confirm that the designated export covers the full requested interval (export job
  parameters); days outside it read as zero today. Confirm the header contains every mapped column.

Record per connector and step: date, source id, run id, pass/fail, the compared counts and codes, and any
explicit exception, in the internal validation record (`internal_validation_checklist.md`).

## Follow-ups (owners)

- Data (Tributary): mapping validators for Elasticsearch (field caps) and Splunk (fieldsummary) so a renamed
  filter field fails the health test; a declared covered period for file exports; SQLSTATE-based
  `unauthorized` for SQL dialects (`42501`, MySQL 1142/1143, MSSQL 229/230).
- Core (Keel): pass `source_status` into the jobs list if analysts need it outside the coverage view.
