# SQL view sources (03D)

ARGUS reads user activity monitoring (UAM) records from an approved database view without changing them. It runs
only fixed query templates with bound parameters. It never runs free-form SQL or SQL written by a model.

Code: `backend/src/argus/adapters/sql/`. Tests: `backend/tests/test_adapters_sql.py` (always run) and
`backend/tests/test_adapters_sql_integration.py` (run only when a scratch database DSN is set).

## Drivers

| Dialect | Driver (optional extra) | Read-only enforcement | Statement timeout |
|---|---|---|---|
| `postgres` | `psycopg` 3 (`postgres`) | `default_transaction_read_only=on` and `conn.read_only` (every transaction `BEGIN READ ONLY`) | `statement_timeout` |
| `mysql` | `pymysql` (`mysql`) | `SET SESSION TRANSACTION READ ONLY` and `START TRANSACTION READ ONLY` for each query | `max_execution_time` (SELECT only) and the client read timeout |
| `mssql` | `pyodbc` + an ODBC driver and `libodbc` (`mssql`) | `ApplicationIntent=ReadOnly` and `readonly=True`. **The login must hold `db_datareader` only.** SQL Server has no session-level read-only transaction. | `Connection.timeout` |

Each query opens a connection, runs one statement, rolls back and closes the connection. Nothing is committed.

If a driver is missing or broken, only that dialect is disabled. `pyodbc` without `libodbc.so.2` is one example.
For that dialect, `dialect_availability()` returns the reason. The adapter's `capabilities()` reports
`stream/aggregate/evidence_lookup = false`, and `health()` reports `unavailable` with reason `driver_unavailable`.
Every request returns `failed` coverage and never an empty success. The other dialects keep working.

The database host must be in `ARGUS_EGRESS_ALLOWLIST`, the same allowlist that HTTP sources use.

## Source configuration

A `SourceConfig` uses `kind: "sql"` and has `read_only: true`. It holds a `secret_ref` that names the mounted
password file, plus these `options`. Every option is required unless marked optional.

| Option | Meaning |
|---|---|
| `host`, `port`, `database`, `user` | Connection target. The user must be a read-only login. |
| `connect_timeout_seconds` | Login timeout (at most 300) |
| `statement_timeout_seconds` | Per-statement limit (at most 3600) |
| `sslmode` | PostgreSQL only (optional). Defaults to `verify-full`; `verify-ca` is also accepted. Weaker modes (`require`, `prefer`, `allow`, `disable`) are refused with `tls_required` unless the host is in `ARGUS_EGRESS_HTTP_ALLOWLIST` (the explicit plaintext exception), where an unset mode means `prefer`. |
| `ca_file` | Optional CA bundle (PEM path) for the server certificate, PostgreSQL (`sslrootcert`) and MySQL. Defaults to `ARGUS_CA_BUNDLE`; with neither, the driver's default trust store is used. |
| `odbc_driver`, `encrypt` | SQL Server only. The name of the installed ODBC driver, and whether to encrypt (default yes; `false` needs the plaintext exception). |

MySQL connections always use TLS with certificate and host name verification (CA from `ca_file` or
`ARGUS_CA_BUNDLE`), unless the host is in `ARGUS_EGRESS_HTTP_ALLOWLIST`, which connects without TLS.

## Approved view (`ApprovedView`)

| Field | Meaning |
|---|---|
| `dialect` | `postgres`, `mysql` or `mssql` |
| `relation` | `view` or `schema.view`. Each part must match `[A-Za-z_][A-Za-z0-9_]*` (at most 63 characters) and is quoted for the dialect. |
| `mapping` | A `FieldMapping` (`adapters/common.py`). It holds the id, version, approval and approver reference, the subject and timestamp columns, the timezone semantics and the targets. |
| `tiebreaker_column` | Must be NOT NULL and unique per row, ideally an integer or text key. It orders rows that share a timestamp, becomes the default `source_event_id` and locates evidence (`raw_locator = key:<json>`). |
| `max_page_size` | Rows per page (at most 10,000) |

### Timestamp column

The timestamp column must be a native temporal type. Text values are rejected as `invalid_timestamp` because a
range filter on text would compare strings. `mapping.timestamp_formats` is not used for SQL; set it to
`["iso8601"]`. Choose one of these:

- **Timezone-aware** (`timestamptz`, `datetimeoffset`): set `timestamps_carry_offset: true`. Interval bounds are
  passed as UTC instants. PostgreSQL sessions run with `TimeZone=UTC`.
- **Naive wall-clock** (`timestamp`, `DATETIME`, `datetime2`): set `timezone` to the IANA zone the values are
  written in. Use `"UTC"` when the source stores UTC. Bounds are converted to naive local time in that zone. If
  the zone observes DST, rows in the repeated or skipped hour are rejected (`ambiguous_local_time`,
  `nonexistent_local_time`). The native COUNT can still include those rows, and a `local_time_column` warning
  says so. Prefer a UTC or timezone-aware column.

## Query templates

These are the only statements the adapter runs. `?` stands for the dialect's placeholder (`%s` for PostgreSQL
and MySQL). Identifiers are validated and quoted.

```
page:   SELECT <mapped columns> FROM <relation>
        WHERE <subject> IN (?, ...) AND <ts> >= ? AND <ts> < ? AND <tiebreaker> IS NOT NULL
          [AND (<ts> > ? OR (<ts> = ? AND <tiebreaker> > ?))]          -- keyset cursor
        ORDER BY <ts>, <tiebreaker> LIMIT ?                             -- mssql: OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY
count:  SELECT COUNT(*) FROM <relation> WHERE <same scope>
by day: SELECT <subject>, COUNT(*) FROM <relation> WHERE <same scope, one UTC bucket> GROUP BY <subject>
lookup: SELECT <mapped columns> FROM <relation> WHERE <same scope> AND <tiebreaker> = ? LIMIT 2
probe:  SELECT * FROM <relation> WHERE 1 = 0                            -- column names only
```

Aggregation runs one grouped COUNT for each UTC day or hour bucket, with the bucket bounds as parameters. The
result therefore does not depend on dialect date functions or the session time zone. If
`max_queries_per_source` stops the run early, the remaining buckets are reported as `None` (unknown) and coverage
is `truncated`.

The cursor holds the last row's raw timestamp, tiebreaker and rows emitted so far. It is tied to the request scope
and the view version, signed with the deployment cursor key (`<state_dir>/cursor.key`, HMAC domain `argus.cursor.v1\0`) so the row count cannot be
reset to escape a budget (an edited cursor is `cursor_invalid`), and stays valid across rows that share a
timestamp. Evidence lookup never widens scope: a key outside
the requested subjects or interval returns `not_found`.

## Permission denials (04D)

A driver error that is a permission or login denial becomes `unauthorized` (coverage `unauthorized`, health
`unauthorized`, evidence `unauthorized`) instead of `query_failed` / `connect_failed`. Only code fields are read,
never the message text (which may echo values), and the stored detail is the exception class name:

| Driver | Field | Denial codes |
|---|---|---|
| psycopg (PostgreSQL) | `e.sqlstate` | `42501` insufficient_privilege, `28000` / `28P01` invalid authorization |
| pymysql (MySQL) | `e.args[0]` (errno) | `1142` / `1143` table / column access denied, `1044` database access denied, `1045` login denied |
| pyodbc (SQL Server) | `e.args[0]` (SQLSTATE) | `28000`; `42000` only with native error `229`, `230`, `262`, `300`, `916` or `4060` (`42000` also covers syntax errors) |

Site check: run a test scope with a login lacking `SELECT` on the view; expect `unauthorized` windows and
source status `unauthorized`.

## Mapping a site UAM view

ARGUS ships no vendor schema. For each UAM view the operator:

1. Lists the view's columns, for example with the `check_view()` probe or the database catalog.
2. Fills this template. Leave out targets the view does not have; they stay null and are never invented.

   | NormalizedEvent field | View column | Notes |
   |---|---|---|
   | `timestamp` (`mapping.timestamp_field`) | | Native temporal type. Declare the zone or offset semantics. |
   | `subject_ref` (`mapping.subject_field`) | | The account or identity key the scope resolves to |
   | tiebreaker (`tiebreaker_column`) | | Unique, NOT NULL |
   | `source_event_id` | | Optional. Defaults to the tiebreaker value. |
   | `device_ref`, `action`, `resource`, `outcome`, `tenant` | | Optional |
   | `process.name`, `process.pid`, `process.parent_name`, `process.parent_pid`, `process.command_line` | | Optional. PIDs must be integers. Command lines stay inert text. |
   | `precision` | | `second`, `millisecond` or `microsecond` as stored |

3. Runs `check_view(view, SqlSession(source, DIALECTS[dialect], settings))` before approval. It reports mapped
   columns the view lacks (`missing`) and near-misses that differ only in letter case (`case_mismatch`, because
   quoted identifiers are case-sensitive in PostgreSQL).
4. Records approval in `mapping.approved` and `approved_by`. The adapter refuses an unapproved mapping. After
   approval, `health()` reruns the probe and reports `degraded` if the view no longer has the mapped columns.

## Verification status

- PostgreSQL 17.12 and MySQL 8.4.13 were verified locally against throwaway servers populated with opaque
  structural rows (`test_adapters_sql_integration.py`). The checks were: native COUNT equals the streamed count,
  keyset paging over duplicate timestamps and resume from a cursor, grouped daily counts, refusal of INSERT
  inside the adapter's session, and the statement timeout.
- SQL Server is **unverified**. `pyodbc` cannot load here because `libodbc.so.2` is missing. The unit tests cover
  only its SQL text and connection string.
- No real UAM source has been checked. Reconciling against a site source is still `site_pending`.

Running the integration tests needs a scratch database whose login can CREATE and DROP tables:

```
ARGUS_TEST_PG_DSN="host=... port=... dbname=... user=... password=..." \
ARGUS_TEST_MYSQL_DSN="host=... port=... dbname=... user=... password=..." \
uv run pytest tests/test_adapters_sql_integration.py
```
