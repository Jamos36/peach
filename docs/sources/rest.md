# Internal REST sources (03E)

A declarative, operator-approved connector reads events from an internal HTTP JSON API. All requests go through
`argus.net.async_egress_client`, which checks every request and every redirect hop against the egress allowlist.

Code: `backend/src/argus/adapters/rest/`. Tests: `backend/tests/test_adapters_rest.py` (`httpx.MockTransport`).

## Connector definition (`RestConnector`)

| Field | Meaning |
|---|---|
| `id`, `version`, `approved`, `approved_by` | The adapter refuses an unapproved connector. The `mapping` must also be approved. |
| `base_url` | `https://host[:port][/prefix]`. No credentials or query string. Checked against the egress allowlist when the adapter is built. |
| `auth` | `null`, `{"kind": "bearer"}` (sends `Authorization: Bearer <token>`) or `{"kind": "header", "header": "X-Api-Token"}` (sends the raw token). The token is read at use time from the mounted secret named by `SourceConfig.secret_ref`, and it is never logged or stored. |
| `health_path` | GET target for `health()` |
| `capabilities_path`, `capabilities_fields_path` | Optional probe. If the response lists field names at the given JSON path, every mapped field must be in that list or health reports `degraded`. |
| `events_path` | GET target for event pages |
| `params` | `subject_param` with `subject_style` (`repeat`: `?s=a&s=b`, or `comma`: `?s=a,b`); `start_param` (inclusive) and `end_param` (exclusive); `time_format` (`iso8601`, `epoch_seconds`, `epoch_millis`) |
| `items_path`, `total_path` | Dotted JSON paths to the item list and the optional total |
| `pagination` | `token` (`token_param` and `next_token_path`), `offset` (`offset_param`) or `link` (the RFC 8288 `Link: rel="next"` header). All styles also need `page_size_param`. |
| `page_size`, `max_pages` | Items per request (at most 10,000) and pages per stream call. Reaching `max_pages` truncates the call and returns a resumable cursor. |
| `mapping` | A `FieldMapping` over flattened item fields (`{"subject": {"id": ..}}` becomes `subject.id`) |
| `rate_limit` | `requests_per_second` and `burst`: a token bucket shared by all adapters for the same source |
| `timeouts` | `connect_seconds` and `read_seconds` |
| `retention_days` | Optional. The history the API owner documents (days). Days before `now - retention_days` are `absent` / `before_retention`, never zero (04D). Unset: retention unknown, nothing marked absent; do not request older days or treat them as unverified. |
| `retry` | `max_attempts` (1 to 10, including the first attempt), `backoff_initial_seconds`, `backoff_max_seconds` (at most 300), `retry_after_cap_seconds`, and `retry_statuses` (transient codes only: 408, 425, 429, 500, 502, 503, 504) |

Endpoint paths must be absolute paths with no host, query, `..` or `//`. Unbounded retries are rejected when the
config is validated: a missing, zero, negative, infinite or over-cap attempt count, or an infinite backoff.

## Runtime behaviour

- **Redirects.** Redirects are followed only within the base URL's scheme, host and port, for at most 3 hops.
  A redirect or `Link: next` URL that points elsewhere fails with `off_domain_redirect` before any request is
  sent. A host outside the allowlist fails with `egress_denied`. A redirect loop fails with
  `too_many_redirects`.
- **Retries.** Only transport errors, timeouts and the configured statuses are retried. Backoff is
  `initial * 2^(n-1)`, capped at `backoff_max_seconds`. A `Retry-After` header (seconds or an HTTP date) is
  honoured up to `retry_after_cap_seconds`. A longer `Retry-After` stops retrying with
  `retry_after_exceeds_cap` instead of retrying early. When attempts run out, the code is
  `<cause>_retries_exhausted`. 401 and 403 return `unauthorized` and are never retried.
- **Repeated page token.** If a token or `Link` URL repeats one already used in the same stream call, paging
  stops. That page's records are kept. The page is marked `truncated` and not resumable, coverage is
  `truncated` with reason `repeated_page_token: ...`, and a `repeated_page_token` notice tells the operator to
  check the connector's next-token path and the source's paging, then rerun.
- **Scope.** The source is asked for exactly the requested subjects and interval. Records it returns outside
  that scope are dropped and counted in an `outside_scope` notice, never passed on. Malformed items are counted
  by reason in `rows_rejected`.
- **Failures.** A failed request yields `failed` coverage and a cursor at the last completed page
  (`resumable`). Cursors are bound to the request scope and signed with the deployment cursor key
  (`<state_dir>/cursor.key`, HMAC domain `argus.cursor.v1\0`), so the position and the emitted-row count cannot be edited (`cursor_invalid`). Error codes never contain URLs, tokens or response bodies.
- **Estimate.** Uses the source-reported total (one request with page size 1) when `total_path` is set.
  Otherwise the row count is unknown.
- **Aggregate.** Not supported natively. Every bucket count is `None` (unknown) and coverage is `unknown`.
  `capabilities().aggregate` is false.
- **Evidence lookup.** Not supported by the generic connector. It returns `unavailable`.

## Verification status

Only local mock-transport tests have been run. No internal REST source has been checked. Each site connector
stays `site_pending` until it is checked against its own API: paging, totals and rate limits.
