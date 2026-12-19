# Elasticsearch and OpenSearch source (03B)

Module `elastic` (package `argus.adapters.elastic`). Talks to the cluster REST API with `httpx` through the
egress allowlist (`argus.net`); no vendor SDK (D-005). Status: implemented and tested against a fake that
replays the documented API shapes. **Not verified against a real cluster** (`site_pending`, D-011).

## Configuration

A source record (`SourceConfig`) with `kind: "elastic"`, `read_only: true`, a `secret_ref` and these
`options`. Every bound is site configuration; there are no defaults.

| Option | Meaning |
|---|---|
| `url` | Cluster base URL, e.g. `https://search.corp.internal:9200`. The host must be in `ARGUS_EGRESS_ALLOWLIST`. Redirects are not followed. |
| `flavor` | `elasticsearch` or `opensearch`. Checked against `GET /`; a mismatch makes the source unavailable. |
| `index` | Comma-separated specific indices, aliases or data streams (patterns such as `uam-*` allowed). `*` and `_all` are refused. |
| `scheme` | `apikey` (secret file holds the encoded API key, sent as `Authorization: ApiKey ...`) or `basic` (secret file holds `user:password`). |
| `tiebreaker_field` | Unique keyword field (e.g. an event id). Required for OpenSearch and for clusters without usable point in time. |
| `page_size` | Hits per search request (at most 10000). |
| `pit_keep_alive_seconds` | Point-in-time keep-alive, renewed on every page. Cursors expire this long after their last page. |
| `timeout_seconds` | Per-request HTTP timeout. |
| `max_buckets` | Composite aggregation page size. |
| `max_bucket_pages` | Composite pages per aggregation; reaching it marks the aggregate truncated (counts unknown). |
| `ca_file` | Optional internal CA bundle path inside the container. |

The field mapping is the shared `FieldMapping` (same as file export): it must be approved, names the
timestamp and subject fields, mapped targets and timestamp formats (`iso8601`, `epoch_millis`,
`epoch_seconds`). Elasticsearch dates are UTC or carry an offset, so declare `timestamps_carry_offset: true`.
The subject field must be a `keyword` field (exact `terms` match).

## Behaviour

- **Scope.** Every search, count and aggregation uses one filter: `terms` on the subject field with exactly
  the requested subjects, `range` on the timestamp with `gte` start and `lt` end, and a `term` on the mapped
  tenant field when a tenant is requested (a tenant request without a mapped tenant field is refused).
  `_source` is limited to the timestamp, subject, required and requested mapped fields. Returned hits are
  re-checked; anything outside scope is dropped and reported (`out_of_scope_dropped`).
- **Ordering and paging.** Sort by timestamp, then `_shard_doc` inside an Elasticsearch point in time (7.12+),
  otherwise by `tiebreaker_field` (OpenSearch, with point in time from 2.4). Paging uses `search_after`, so
  repeated timestamps across a page boundary produce no duplicates or gaps.
- **Snapshots and expiry.** The cursor carries the point-in-time id, `search_after` values, per-subject
  counts and an expiry time; it is bound to the request scope and signed with the deployment cursor key
  (`<state_dir>/cursor.key`), so an edited cursor is refused (`cursor_invalid`). An expired point in time (by clock or
  `search_context_missing_exception`) yields a `cursor_expired` warning, truncated coverage and
  `resumable: false`. The stream is never restarted silently. Without point in time (OpenSearch < 2.4) the
  adapter reports `snapshot_pagination: false`; results can change between pages.
- **Cleanup.** The point in time is deleted (`DELETE /_pit` or `DELETE /_search/point_in_time`) when a
  stream finishes or hits its budget, and on `cancel(run_id)`. After a transport failure it is kept for the
  resume cursor and otherwise expires at its keep-alive.
- **Totals.** `estimate()` uses `_count` over the same scope. The first page reports `hits.total` with
  `track_total_hits: true` only when its relation is `eq`; a `gte` total is reported as a lower bound
  warning (`total_lower_bound`), never as exact. Shard failures or timeouts mark coverage truncated.
- **Aggregation.** Composite aggregation of subject `terms` x UTC `date_histogram` (`1d` or `1h`), paged by
  `after_key`. Every subject x bucket is returned explicitly; absent buckets are 0 only when the aggregation
  completed, otherwise unknown.
- **Errors.** Reported as codes (`unauthorized`, `http_500`, `transport_error`, `egress_denied`,
  `secret_unavailable`, ...). No URL, query or response body is kept or logged.
- **Mapping validator (04D).** A renamed or removed subject or timestamp field would make the scoped query match
  nothing (read as zero). When an aggregate or a stream finds no record at all for its scope, the adapter calls
  `POST <index>/_field_caps?fields=<subject>,<timestamp>[,<tenant>]&include_unmapped=true`, first over all
  configured indices, then with an `index_filter` range on the timestamp for the request interval. A field
  absent everywhere, or unmapped in any index holding data in the interval, fails the request with
  `mapping_field_missing` (coverage `failed`, never zero). No index with data in the interval: the zero is true.
  `health()` runs the unfiltered check and reports `degraded` (`mapping_field_missing: <fields>`). `_field_caps`
  is covered by the `read` privilege; a denial is `unauthorized`. Field names only, never values.
- **Retention.** `retention_floor` (`min` aggregation of the timestamp over the configured indices) bounds the
  run; earlier days are `absent` / `before_retention`.

## Required read-only role

Grant only `read` and `view_index_metadata` on the configured indices. No cluster privileges beyond what
point in time needs, no write, manage or `all` privileges.

Elasticsearch (role for an API key or user):

```json
{
  "cluster": [],
  "indices": [
    { "names": ["uam-*"], "privileges": ["read", "view_index_metadata"] }
  ]
}
```

OpenSearch security plugin: a role with index permissions `read` and `indices:monitor/settings/get` plus
`indices:data/read/point_in_time/create` and `indices:data/read/point_in_time/delete` on the same index
patterns, and cluster permission `cluster:monitor/main` for the version probe. Confirm the exact action
names against the site's OpenSearch version during validation.

Do not use a role that can read other indices: the adapter scopes queries, but least privilege is the
control the site can audit.

## Site validation (required before `done`)

Run with an authorized analyst scope and record only counts and an internal report reference in
`VALIDATION.md`.

1. `health()` returns `ok`; `capabilities().snapshot_pagination` matches the cluster version.
2. Pick a scope (subjects, interval) and run the native query in Kibana / Dev Tools or OpenSearch
   Dashboards with the same filter (`terms` on the subject field, `range` `gte`/`lt` on the timestamp):
   `GET <index>/_count`. Compare with `estimate().rows`, the first page `matched_total` and the sum of
   `returned` across all pages. All three must match (allowing for rejected rows, which are reported).
3. Compare `aggregate()` per-day counts with a native `date_histogram` (`time_zone: UTC`) over the same
   scope.
4. Choose an interval with many events at identical timestamps; stream with a small `page_size` and
   confirm no duplicate `raw_locator` and the total still matches.
5. Interrupt a stream (stop consuming after one page), resume from its cursor within the keep-alive and
   confirm the same total; resume after the keep-alive and confirm `cursor_expired` with truncated
   coverage.
6. After a finished and a cancelled stream, confirm `open_contexts` in `GET _nodes/stats/indices/search`
   returns to its prior value (Elasticsearch) or `GET _search/point_in_time/_all` (OpenSearch) shows no
   point in time left by ARGUS.
7. Repeat on OpenSearch if the site runs both.
8. Mapping validator: on a test index (or alias) whose documents carry the subject under another name, run a
   test scope and confirm coverage `failed` / `mapping_field_missing` and `health()` `degraded`; compare with
   `GET <index>/_field_caps?fields=<subject>,<timestamp>&include_unmapped=true`. Confirm the site's OpenSearch
   version accepts `index_filter` on `_field_caps`.
