# Splunk source (03C)

Module `splunk` (package `argus.adapters.splunk`). Uses the Splunk REST search job API with `httpx`
through the egress allowlist (`argus.net`); no SDK (D-005). Status: implemented and tested against a fake
that replays the documented API shapes. **Not verified against a real Splunk instance** (`site_pending`,
D-011).

## Configuration

A source record (`SourceConfig`) with `kind: "splunk"`, `read_only: true`, a `secret_ref` whose file holds
a Splunk authentication token (sent as `Authorization: Bearer ...`), and these `options`. Every bound is
site configuration; there are no defaults.

| Option | Meaning |
|---|---|
| `url` | Management endpoint, e.g. `https://splunk.corp.internal:8089`. Host must be in `ARGUS_EGRESS_ALLOWLIST`. Redirects are not followed. |
| `page_size` | Rows per results request (`count`), at most 50000. |
| `max_results` | Rows retrieved per stream at most (also capped by the request budget `max_rows`). |
| `result_limit` | The site's result cap for this search (`maxresultrows` / job result limit). A `resultCount` at or above it marks the result truncated. |
| `poll_interval_seconds`, `poll_timeout_seconds` | Job status polling. On timeout the job is cancelled and coverage is failed. |
| `job_ttl_seconds` | Job `timeout` (ttl). Cursors expire this long after their last access. |
| `timeout_seconds` | Per-request HTTP timeout. |
| `ca_file` | Optional internal CA bundle path inside the container. |

Two approved artifacts are also required:

- **Search template** (`SearchTemplate`): id, version, approver reference and a plain base search such as
  `index=uam sourcetype="proc"`. Pipes, subsearches (`[...]`), macros (backticks), backslashes,
  parentheses, unbalanced quotes and time modifiers (`earliest`, `latest`, `_index_earliest`,
  `_index_latest`, and the legacy `starttime(u)`, `endtime(u)`, `daysago`, `hoursago`, `minutesago`,
  `monthsago`, `searchtimespan*`) are refused. Without backslashes every `"` opens or closes a string, and
  without parentheses the template cannot close the group the adapter wraps it in, so neither the template
  nor a subject value can widen scope, add commands or write. Express alternatives as separate approved
  templates instead of `( ... OR ... )`.
- **Field mapping** (shared `FieldMapping`): timestamp field `_time` with `iso8601` and
  `timestamps_carry_offset: true`; subject field; mapped targets. Field names must match
  `[A-Za-z_][A-Za-z0-9_.]*`.

## Behaviour

- **Search string.** `search (<template>) (<subject>="v1" OR ...) | where '<subject>'="v1" OR ... |
  fields _time, <requested fields> | fields - _raw | sort 0 _time`, with `earliest_time`/`latest_time` set
  to the request interval as epoch seconds (`latest` is exclusive). Every value is a quoted, escaped string
  literal (`\` and `"` escaped; newlines refused). The `where` clause is an exact match, so a wildcard in a
  subject reference cannot widen scope. Returned rows are re-checked; out-of-scope rows are dropped and
  reported.
- **Lifecycle.** `POST /services/search/jobs` (`exec_mode=normal`), poll `GET /services/search/jobs/{sid}`
  (`dispatchState`, `isDone`, `isFailed`, `isFinalized`, `resultCount`, `messages`), then
  `GET .../results?output_mode=json&offset=&count=` in bounded pages. The job is deleted after the last page
  and cancelled (`POST .../control action=cancel`) on `cancel(run_id)` or poll timeout.
- **Result-limit detection.** Coverage is truncated, even when every HTTP call returned 200, if the job was
  finalized, `resultCount` reached `result_limit`, Splunk reported a limit or truncation message, or fewer
  rows were retrievable than `resultCount`. Only a reason code is kept; message text is never copied.
- **Resume and expiry.** The cursor carries the search id, offset and per-subject counts, bound to the
  request scope and signed (HMAC-SHA256, key `<state_dir>/cursor.key`); an edited or foreign cursor is
  refused (`cursor_invalid`), and the search id is re-checked against `[A-Za-z0-9_.@-]+` before any request. After an interrupted page, resuming continues from the offset in the same job. If the job
  has expired, the stream reports `cursor_expired` with truncated coverage and does not rerun the search.
- **Aggregation.** Same scoped search with `eval argus_bucket=floor(_time/<step>)*<step> | stats count by
  argus_bucket <subject>` (UTC buckets independent of the user's time zone). Truncation rules apply; counts
  are unknown when truncated.
- **Mapping validator (04D).** When an aggregate or stream job returns no result at all, one bounded
  validation job runs over the same interval: `search (<template>) | head <field_check_rows> | stats count AS
  argus_total, count(<subject>) AS argus_f0, count(<timestamp>) AS argus_f1[, count(<tenant>) ...]`. It keeps
  the approved-template pattern (the approved base search unchanged, an adapter-generated pipeline after it, no
  values interpolated), returns counts only and is not subject-scoped (a scoped check could not tell a renamed
  field from a true zero). Records in the sample but a mapped field counted zero: `mapping_field_missing`,
  coverage `failed`, never zero. No record in the interval: the zero is true. The job is deleted afterwards.
  `health()` runs it over the last day (`degraded`, `mapping_field_missing: <fields>`). `field_check_rows`
  (option, default 10,000, max 1,000,000) bounds the sample (most recent events first): a field renamed only in
  the latest events of a long interval is reported missing (failed, not zero), a field present in older events
  only is not distinguished from sparse use.
- **Retention (declared).** Splunk's own floor would need a `| metadata` or `tstats` search outside the
  approved template, so it is declared: optional `retention_days` in the approved definition (the index's
  `frozenTimePeriodInSecs`, as whole days, rounded down). Days before `now - retention_days` are `absent` /
  `before_retention`, never zero. Unset: retention unknown, nothing is marked absent (older days may read as
  zero; see the site check).
- **Estimate / evidence.** Splunk gives a count only after the search runs, so `estimate()` reports rows as
  unknown. Results are job-scoped, so `evidence_lookup` is not offered; rerun the scoped search.

## Required read-only role

Create a dedicated role (not `admin`, `power` or `sc_admin`) and a token for a service account holding only
that role:

- `srchIndexesAllowed` and `srchIndexesDefault`: only the specific indexes named in the approved template.
- Capabilities: `search` and `rest_properties_get` (for `/services/server/info`). Do not grant `delete_by_keyword`,
  `admin_all_objects`, `edit_*`, `schedule_search`, `run_collect`, `run_mcollect`, `output_file` or any
  `rtsearch` / `indexes_edit` capability.
- Set `srchJobsQuota`, `srchDiskQuota` and `srchMaxTime` to site limits; record `maxresultrows` from
  `limits.conf` and set `result_limit` to it.

## Site validation (required before `done`)

Run with an authorized analyst scope and record only counts and an internal report reference in
`VALIDATION.md`.

1. `health()` returns `ok` with the token; a token without the role returns `unauthorized`.
2. Run the approved native search in Splunk Web with the same base search, subject filter and time range
   (epoch earliest/latest) and `| stats count`. Compare with the first page `matched_total` and the sum of
   `returned` across pages (plus reported rejected rows). They must match.
3. Compare `aggregate()` with the native `| eval b=floor(_time/86400)*86400 | stats count by b <subject>`.
4. Choose a scope whose result exceeds `maxresultrows`: confirm the request succeeds but coverage is
   `truncated` with `result_limit_reached` or `source_limit_message`.
5. Cancel a running stream and confirm the job is gone in the Job Inspector; confirm finished streams leave
   no job behind.
6. Resume a stream within the job ttl (same total) and after it (`cursor_expired`, truncated coverage).
7. Mapping validator: on a test sourcetype carrying the subject under another field name, confirm coverage
   `failed` / `mapping_field_missing`; compare with a native `| fieldsummary` of the base search.
8. Declared retention: set `retention_days` from `frozenTimePeriodInSecs`; confirm the run note counts the
   periods before the floor and that the native earliest event (`| metadata type=sourcetypes`, run natively)
   is not later than the floor.
