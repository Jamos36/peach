"""03D SQL view adapter: templates, identifiers, injection, driver absence, paging, accounting.
Structural fixtures only; an in-memory SQLite stands in for the driver connection (dialect-neutral logic)."""

import asyncio
import base64
import importlib
import json
import sqlite3
import ssl
import types
from datetime import UTC, datetime, timedelta

import certifi
import pytest
from pydantic import ValidationError

from argus.adapters.file_export import FieldMapping, MappingNotApproved
from argus.adapters.sql import (
    DIALECTS,
    ApprovedView,
    Dialect,
    SqlOptions,
    SqlViewAdapter,
    Templates,
    check_columns,
    check_view,
    dialect_availability,
)
from argus.adapters.sql import dialects as dialects_mod
from argus.adapters.sql.dialects import TlsRequired
from argus.contracts import (
    AggregateRequest,
    Budgets,
    CoverageState,
    EventRef,
    EvidenceStatus,
    HealthStatus,
    Interval,
    SourceAdapter,
    SourceRequest,
)
from argus.db import SourceConfig
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=2))
SRC = SourceConfig(
    id="src-1",
    kind="sql",
    name="src-1",
    read_only=True,
    secret_ref="sql-src-1",
    options={
        "host": "db.corp.internal",
        "port": 5432,
        "database": "uam",
        "user": "reader",
        "connect_timeout_seconds": 5,
        "statement_timeout_seconds": 30,
    },
)


def _mapping(**kw):
    data = {
        "id": "view-map",
        "version": "1",
        "approved": True,
        "approved_by": "reviewer-1",
        "timestamp_field": "ts",
        "subject_field": "subj",
        "fields": {"resource": "res", "action": "act"},
        "timestamp_formats": ("iso8601",),
        "timestamps_carry_offset": True,
        "precision": "second",
    }
    return FieldMapping(**(data | kw))


def _view(**kw):
    data = {
        "dialect": "postgres",
        "relation": "uam.activity",
        "mapping": _mapping(),
        "tiebreaker_column": "id",
        "max_page_size": 2,
    }
    return ApprovedView(**(data | kw))


def _req(**kw):
    data = {
        "run_id": "run-1",
        "source_id": "src-1",
        "subject_refs": ("subj-a",),
        "fields": ("resource", "action"),
        "interval": IV,
    }
    return SourceRequest(**(data | kw))


# --- an SQLite stand-in for a DB-API driver connection ----------------------------------------------------

sqlite3.register_converter("TSTEXT", lambda b: datetime.fromisoformat(b.decode()))
SQLITE = Dialect("sqlite-test", "sqlite3", '"', '"', "?", False, None, lambda *a: None)


class _Cur:
    def __init__(self, cur, log):
        self.cur, self.log = cur, log

    def execute(self, sql, params=()):
        self.log.append((sql, list(params)))
        self.cur.execute(sql, [p.isoformat(" ") if isinstance(p, datetime) else p for p in params])

    @property
    def description(self):
        return self.cur.description

    def fetchall(self):
        return self.cur.fetchall()


class _Conn:
    def __init__(self, path, log):
        self.c = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES)
        self.c.execute("PRAGMA query_only = ON")
        self.log = log

    def cursor(self):
        return _Cur(self.c.cursor(), self.log)

    def rollback(self):
        self.c.rollback()

    def close(self):
        self.c.close()


def _db(tmp_path, rows, ts_type="TSTEXT"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "view.sqlite"
    c = sqlite3.connect(path)
    c.execute(f"CREATE TABLE activity (id INTEGER, ts {ts_type}, subj TEXT, res TEXT, act TEXT)")
    c.executemany(
        "INSERT INTO activity VALUES (?, ?, ?, ?, ?)",
        [(i, t.isoformat(" ") if isinstance(t, datetime) else t, s, r, a) for i, t, s, r, a in rows],
    )
    c.commit()
    c.close()
    return path


def _adapter(tmp_path, rows, view=None, ts_type="TSTEXT", state=None):
    path, log = _db(tmp_path, rows, ts_type), []
    view = view or _view(relation="activity")
    settings = Settings(state_dir=state or tmp_path / "state")
    return SqlViewAdapter(SRC, view, settings, connect=lambda: _Conn(path, log), dialect=SQLITE), log


def _pages(adapter, req):
    async def go():
        return [p async for p in adapter.stream_pages(req)]

    return asyncio.run(go())


def _row(i, minutes, subj="subj-a", res="res-1"):
    return (i, T0 + timedelta(minutes=minutes), subj, res, "act-1")


# --- templates and identifiers ----------------------------------------------------------------------------


def test_page_template_per_dialect_binds_every_value():
    after = (T0, 7)
    pg_sql, params = Templates(_view(), DIALECTS["postgres"]).page(
        ("subj-a", "subj-b"), T0, T0 + timedelta(1), after, 3
    )
    assert pg_sql == (
        'SELECT "act", "id", "res", "subj", "ts" FROM "uam"."activity" WHERE "subj" IN (%s, %s) '
        'AND "ts" >= %s AND "ts" < %s AND "id" IS NOT NULL AND ("ts" > %s OR ("ts" = %s AND "id" > %s))'
        ' ORDER BY "ts", "id" LIMIT %s'
    )
    assert params == ["subj-a", "subj-b", T0, T0 + timedelta(1), T0, T0, 7, 3]
    my_sql, _ = Templates(_view(dialect="mysql"), DIALECTS["mysql"]).page(("subj-a",), T0, T0, None, 3)
    assert my_sql.startswith("SELECT `act`, `id`") and my_sql.endswith("ORDER BY `ts`, `id` LIMIT %s")
    ms_sql, _ = Templates(_view(dialect="mssql"), DIALECTS["mssql"]).page(("subj-a",), T0, T0, None, 3)
    assert "FROM [uam].[activity] WHERE [subj] IN (?)" in ms_sql
    assert ms_sql.endswith("ORDER BY [ts], [id] OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY")


def test_count_and_grouped_count_templates():
    t = Templates(_view(), DIALECTS["postgres"])
    sql, params = t.count(("subj-a",), T0, T0)
    assert sql.startswith('SELECT COUNT(*) FROM "uam"."activity" WHERE "subj" IN (%s)') and len(params) == 3
    sql, _ = t.count_by_subject(("subj-a",), T0, T0)
    assert sql.startswith('SELECT "subj", COUNT(*)') and sql.endswith('GROUP BY "subj"')


@pytest.mark.parametrize(
    "relation",
    ['activity"; DROP TABLE x; --', "a.b.c", "a b", "`x`", "[x]", "x--", "1x", "", "a" * 64, "schema..view"],
)
def test_relation_identifiers_are_strictly_validated(relation):
    with pytest.raises(ValidationError):
        _view(relation=relation)


@pytest.mark.parametrize("column", ['ts"', "ts;", "ts)", "t s", "ts/*", "x.y"])
def test_column_identifiers_are_strictly_validated(column):
    with pytest.raises(ValidationError):
        _view(mapping=_mapping(fields={"resource": column}))
    with pytest.raises(ValidationError):
        _view(tiebreaker_column=column)


def test_injection_attempt_in_subject_is_only_a_parameter(tmp_path):
    adapter, log = _adapter(tmp_path, [_row(1, 0)])
    hostile = "subj-a' OR '1'='1"
    pages = _pages(adapter, _req(subject_refs=(hostile,)))
    assert [p.counts.returned for p in pages] == [0]
    assert all(hostile not in sql for sql, _ in log)
    assert any(hostile in params for _, params in log)


def test_unapproved_view_is_refused():
    with pytest.raises(MappingNotApproved):
        SqlViewAdapter(
            SRC, _view(mapping=_mapping(approved=False, approved_by=None)), Settings(), connect=lambda: None
        )


# --- driver availability ----------------------------------------------------------------------------------


def _without(monkeypatch, missing):
    real = importlib.import_module

    def fake(name, *a, **kw):
        if name == missing:
            raise ImportError(f"no {name}")
        return real(name, *a, **kw)

    monkeypatch.setattr(dialects_mod.importlib, "import_module", fake)


def test_absent_driver_disables_only_its_dialect(monkeypatch):
    _without(monkeypatch, "psycopg")
    avail = dialect_availability()
    assert avail["postgres"] and "psycopg" in avail["postgres"]
    pg = SqlViewAdapter(SRC, _view(), Settings())
    caps = pg.capabilities()
    assert not (caps.stream or caps.aggregate or caps.evidence_lookup) and caps.adapter == "sql.postgres"
    health = asyncio.run(pg.health())
    assert health.status is HealthStatus.unavailable and "driver_unavailable" in health.reason
    [page] = _pages(pg, _req())
    assert page.coverage[0].state is CoverageState.failed and page.warnings[0].code == "driver_unavailable"
    assert asyncio.run(pg.estimate(_req())).rows is None
    # MySQL is untouched by the missing PostgreSQL driver.
    assert avail["mysql"] is None
    assert SqlViewAdapter(SRC, _view(dialect="mysql"), Settings()).capabilities().stream


def test_broken_shared_library_counts_as_unavailable(monkeypatch):
    real = importlib.import_module

    def fake(name, *a, **kw):
        if name == "pymysql":
            raise OSError("shared library missing")
        return real(name, *a, **kw)

    monkeypatch.setattr(dialects_mod.importlib, "import_module", fake)
    assert "OSError" in dialect_availability()["mysql"]


def test_database_host_must_be_allowlisted():
    adapter = SqlViewAdapter(SRC, _view(), Settings())  # empty egress allowlist
    if adapter.session.unavailable:
        pytest.skip("psycopg not importable here")
    [page] = _pages(adapter, _req())
    assert page.warnings[0].code == "egress_denied" and page.coverage[0].state is CoverageState.failed


# --- read-only sessions and timeouts (driver calls captured, no server) ------------------------------------


class _Rec:
    def __init__(self):
        self.calls, self.read_only, self.timeout = [], None, None

    def cursor(self):
        rec = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                rec.calls.append(sql)

        return C()


OPTS = SqlOptions(
    host="db.corp.internal",
    port=1,
    database="uam",
    user="reader",
    connect_timeout_seconds=5,
    statement_timeout_seconds=30,
    odbc_driver="ODBC Driver 18 for SQL Server",
)


def test_postgres_session_is_read_only_with_statement_timeout():
    seen = {}
    rec = _Rec()
    drv = types.SimpleNamespace(connect=lambda **kw: seen.update(kw) or rec)
    conn = DIALECTS["postgres"].connect(drv, OPTS, "pw")
    assert conn.read_only is True and seen["autocommit"] is False
    assert (
        "default_transaction_read_only=on" in seen["options"] and "statement_timeout=30000" in seen["options"]
    )


def test_mysql_session_is_read_only_with_execution_time_limit():
    rec = _Rec()
    drv = types.SimpleNamespace(connect=lambda **kw: rec)
    DIALECTS["mysql"].connect(drv, OPTS, "pw")
    assert "SET SESSION TRANSACTION READ ONLY" in rec.calls
    assert "SET SESSION max_execution_time = 30000" in rec.calls
    assert DIALECTS["mysql"].begin == "START TRANSACTION READ ONLY"


def test_postgres_requires_verified_tls_by_default_with_site_ca(tmp_path):
    seen = {}
    drv = types.SimpleNamespace(connect=lambda **kw: seen.update(kw) or _Rec())
    DIALECTS["postgres"].connect(drv, OPTS, "pw", ca_file="/etc/argus/ca.pem")
    assert seen["sslmode"] == "verify-full" and seen["sslrootcert"] == "/etc/argus/ca.pem"
    seen.clear()
    DIALECTS["postgres"].connect(drv, OPTS.model_copy(update={"sslmode": "verify-ca"}), "pw")
    assert seen["sslmode"] == "verify-ca" and "sslrootcert" not in seen  # libpq default root store
    for weak in ("prefer", "require", "disable", "allow"):
        with pytest.raises(TlsRequired):
            DIALECTS["postgres"].connect(drv, OPTS.model_copy(update={"sslmode": weak}), "pw")
    # explicit plaintext exception (host in egress_http_allowlist): the configured mode is used as given
    DIALECTS["postgres"].connect(drv, OPTS.model_copy(update={"sslmode": "disable"}), "pw", plaintext_ok=True)
    assert seen["sslmode"] == "disable"
    with pytest.raises(ValidationError):
        SqlOptions.model_validate(OPTS.model_dump() | {"sslmode": "verify-full sslrootcert=/tmp/x"})


def test_mysql_requires_verified_tls_unless_plaintext_allowed():
    seen = {}
    drv = types.SimpleNamespace(connect=lambda **kw: seen.update(kw) or _Rec())
    DIALECTS["mysql"].connect(drv, OPTS, "pw", ca_file=certifi.where())
    ctx = seen["ssl"]
    assert isinstance(ctx, ssl.SSLContext) and ctx.check_hostname and ctx.verify_mode is ssl.CERT_REQUIRED
    seen.clear()
    DIALECTS["mysql"].connect(drv, OPTS, "pw", plaintext_ok=True)
    assert "ssl" not in seen


def test_mssql_unencrypted_needs_plaintext_exception():
    drv = types.SimpleNamespace(connect=lambda s, **kw: _Rec())
    with pytest.raises(TlsRequired):
        DIALECTS["mssql"].connect(drv, OPTS.model_copy(update={"encrypt": False}), "pw")
    DIALECTS["mssql"].connect(drv, OPTS.model_copy(update={"encrypt": False}), "pw", plaintext_ok=True)


def test_session_applies_tls_policy_from_settings(tmp_path):
    (tmp_path / "sql-src-1").write_text("pw")
    host = SRC.options["host"]
    src = SRC.model_copy(update={"options": SRC.options | {"sslmode": "prefer"}})
    seen = {}

    def session(**kw):
        a = SqlViewAdapter(src, _view(), Settings(secrets_dir=tmp_path, egress_allowlist=frozenset({host}),
                                                  ca_bundle=tmp_path / "ca.pem", **kw))
        if a.session.unavailable:
            pytest.skip("psycopg not importable here")
        a.session._driver = types.SimpleNamespace(connect=lambda **k: seen.update(k) or _Rec())
        return a

    [page] = _pages(session(), _req())
    assert page.warnings[0].code == "tls_required" and page.coverage[0].state is CoverageState.failed
    assert not seen
    session(egress_http_allowlist=frozenset({host})).session.connect()
    assert seen["sslmode"] == "prefer"
    src = src.model_copy(update={"options": src.options | {"sslmode": None}})
    session().session.connect()
    assert seen["sslmode"] == "verify-full" and seen["sslrootcert"] == str(tmp_path / "ca.pem")


def test_mssql_connection_requests_read_intent_and_escapes_values():
    seen = {}
    rec = _Rec()
    drv = types.SimpleNamespace(connect=lambda s, **kw: seen.update(s=s, **kw) or rec)
    conn = DIALECTS["mssql"].connect(drv, OPTS, "p}w;x")
    assert "ApplicationIntent=ReadOnly" in seen["s"] and "PWD={p}}w;x}" in seen["s"]
    assert seen["readonly"] is True and conn.timeout == 30


# --- paging, accounting, aggregate, evidence (SQLite stand-in) ---------------------------------------------


def test_conforms_to_protocol(tmp_path):
    adapter, _ = _adapter(tmp_path, [])
    assert isinstance(adapter, SourceAdapter)


def test_keyset_pages_with_duplicate_timestamps_match_native_count(tmp_path):
    rows = [_row(i, 5) for i in (4, 2, 5, 1, 3)] + [_row(6, 1), _row(7, 9, subj="subj-b"), _row(8, 60 * 49)]
    adapter, _ = _adapter(tmp_path, rows)
    pages = _pages(adapter, _req())
    ids = [e.source_event_id for p in pages for e in p.events]
    assert ids == ["6", "1", "2", "3", "4", "5"]
    assert [p.counts.returned for p in pages] == [2, 2, 2]
    assert asyncio.run(adapter.estimate(_req())).rows == len(ids)
    last = pages[-1]
    assert last.next_cursor is None and last.coverage[0].state is CoverageState.examined
    assert last.coverage[0].processed_records == 6
    assert pages[0].events[0].raw_locator == "key:6" and pages[0].events[0].resource == "res-1"


def test_resume_from_cursor_continues_without_duplicates(tmp_path):
    adapter, _ = _adapter(tmp_path, [_row(i, 5) for i in range(1, 6)])
    first = _pages(adapter, _req())[0]
    rest = _pages(adapter, _req(cursor=first.next_cursor))
    assert [e.source_event_id for p in rest for e in p.events] == ["3", "4", "5"]
    assert rest[-1].coverage[0].processed_records is None  # resumed streams don't know earlier pages


def test_signed_cursor_cannot_reset_row_budget(tmp_path):
    adapter, _ = _adapter(tmp_path, [_row(i, 5) for i in range(1, 6)])
    cursor = _pages(adapter, _req(budget=Budgets(max_rows=3)))[0].next_cursor
    payload, mac = cursor.split(".")
    state = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))) | {"n": 0}
    forged = base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":"), sort_keys=True).encode())
    with pytest.raises(ValueError, match="cursor_invalid"):
        _pages(adapter, _req(budget=Budgets(max_rows=3), cursor=forged.decode().rstrip("=") + "." + mac))


def test_cursor_is_bound_to_view_version(tmp_path):
    adapter, _ = _adapter(tmp_path, [_row(i, 5) for i in range(1, 6)])
    cursor = _pages(adapter, _req())[0].next_cursor
    other, _ = _adapter(tmp_path / "b", [], view=_view(relation="activity", mapping=_mapping(version="2")),
                        state=tmp_path / "state")
    for bad in (cursor, "not-base64!", cursor[:-4]):
        with pytest.raises(ValueError):
            _pages(other if bad == cursor else adapter, _req(cursor=bad))


def test_row_budget_truncates_and_marks_coverage(tmp_path):
    adapter, _ = _adapter(tmp_path, [_row(i, i) for i in range(1, 6)])
    pages = _pages(adapter, _req(budget=Budgets(max_rows=3)))
    assert sum(p.counts.returned for p in pages) == 3
    assert pages[-1].truncated and pages[-1].coverage[0].state is CoverageState.truncated


def test_unparseable_timestamps_are_rejected_and_counted(tmp_path):
    rows = [_row(1, 1), (2, "2026-01-01 00:02:00+00:00", "subj-a", "res-1", "act-1")]
    adapter, _ = _adapter(tmp_path, rows, ts_type="TEXT")  # text column: values arrive as strings
    [page] = _pages(adapter, _req())
    assert page.counts.returned == 0 and page.counts.rejected == 2
    assert "invalid_timestamp=2" in page.warnings[0].message


def test_naive_local_column_uses_zone_bounds_and_rejects_ambiguous_hour(tmp_path):
    view = _view(
        relation="activity", mapping=_mapping(timestamps_carry_offset=False, timezone="Europe/Berlin")
    )
    fall = datetime(2026, 10, 25)  # 02:00-03:00 local occurs twice
    rows = [
        (1, fall.replace(hour=1), "subj-a", "res-1", "a"),
        (2, fall.replace(hour=2, minute=30), "subj-a", "res-1", "a"),
    ]
    adapter, log = _adapter(tmp_path, rows, view=view)
    iv = Interval(start=datetime(2026, 10, 24, 22, tzinfo=UTC), end=datetime(2026, 10, 26, tzinfo=UTC))
    pages = _pages(adapter, _req(interval=iv))
    assert log[0][1][1:3] == [datetime(2026, 10, 25), datetime(2026, 10, 26, 1)]  # naive local bounds
    events = [e for p in pages for e in p.events]
    assert [e.timestamp for e in events] == [datetime(2026, 10, 24, 23, tzinfo=UTC)]
    assert events[0].original_offset_minutes == 120
    assert sum(p.counts.rejected for p in pages) == 1


def test_aggregate_counts_per_utc_day_and_respects_query_budget(tmp_path):
    rows = [_row(1, 10), _row(2, 20), _row(3, 60 * 25), _row(4, 30, subj="subj-b")]
    adapter, _ = _adapter(tmp_path, rows)
    res = asyncio.run(
        adapter.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump()))
    )
    assert [b.count for b in res.buckets] == [2, 1, 1, 0]
    assert res.coverage[0].processed_records == 3 and not res.truncated
    capped = asyncio.run(
        adapter.aggregate(AggregateRequest(**_req(budget=Budgets(max_queries_per_source=1)).model_dump()))
    )
    assert [b.count for b in capped.buckets] == [2, None] and capped.truncated
    assert (
        capped.coverage[0].state is CoverageState.truncated and capped.coverage[0].processed_records is None
    )


def test_evidence_lookup_stays_inside_scope(tmp_path):
    adapter, _ = _adapter(tmp_path, [_row(1, 1), _row(2, 2, subj="subj-b")])
    found = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="key:1"), _req()))
    assert found.status is EvidenceStatus.found and found.event.source_event_id == "1"
    other = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="key:2"), _req()))
    assert other.status is EvidenceStatus.not_found
    for loc in ("row:1", "key:[1]", "key:{", "key:true"):
        bad = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator=loc), _req()))
        assert bad.status is EvidenceStatus.not_found and bad.reason == "not a locator of this source"


def test_query_failure_is_failed_coverage_and_resumable(tmp_path):
    adapter, _ = _adapter(tmp_path, [], view=_view(relation="missing_view"))
    [page] = _pages(adapter, _req())
    assert page.coverage[0].state is CoverageState.failed and page.warnings[0].code == "query_failed"
    assert "missing_view" not in page.warnings[0].message


def test_mapping_validator_reports_missing_and_case_mismatch(tmp_path):
    adapter, _ = _adapter(tmp_path, [])
    assert check_view(adapter.view, adapter.session).ok
    check = check_columns(
        _view(mapping=_mapping(fields={"resource": "Res", "device_ref": "host"})),
        ["id", "ts", "subj", "res", "act"],
    )
    assert not check.ok and check.missing == ("Res", "host") and check.case_mismatch == ("Res",)
    unhealthy, _ = _adapter(
        tmp_path / "c", [], view=_view(relation="activity", mapping=_mapping(fields={"device_ref": "host"}))
    )
    health = asyncio.run(unhealthy.health())
    assert health.status is HealthStatus.degraded and "host" in health.reason


# --- permission denial -> unauthorized (SQLSTATE / driver error numbers; messages never kept) -----------------


class _PgDenied(Exception):  # psycopg.errors.InsufficientPrivilege carries .sqlstate
    sqlstate = "42501"


class _PgAuth(Exception):
    sqlstate = "28P01"


class _MyDenied(Exception):  # pymysql.err.OperationalError(errno, message)
    pass


class _OdbcError(Exception):  # pyodbc.Error(sqlstate, message)
    pass


SECRET_TEXT = "permission denied for table secret_tbl_value"


@pytest.mark.parametrize(("exc", "expected"), [
    (_PgDenied(SECRET_TEXT), "unauthorized"),
    (_PgAuth(SECRET_TEXT), "unauthorized"),
    (_MyDenied(1142, SECRET_TEXT), "unauthorized"),
    (_MyDenied(1143, SECRET_TEXT), "unauthorized"),
    (_MyDenied(1044, SECRET_TEXT), "unauthorized"),
    (_MyDenied(1045, SECRET_TEXT), "unauthorized"),
    (_OdbcError("28000", "[SQL Server]Login failed for user (18456) (SQLDriverConnect)"), "unauthorized"),
    (_OdbcError("42000", "[SQL Server]The SELECT permission was denied on the object (229) (SQLExecDirectW)"),
     "unauthorized"),
    (_OdbcError("42000", "[SQL Server]Incorrect syntax near (102) (SQLExecDirectW)"), "query_failed"),
    (_MyDenied(1054, SECRET_TEXT), "query_failed"),
    (RuntimeError(SECRET_TEXT), "query_failed"),
])
def test_permission_denial_maps_to_unauthorized_without_message(exc, expected):
    from argus.adapters.sql.adapter import SqlUnavailable, driver_error

    err = driver_error("query_failed", exc)
    assert isinstance(err, SqlUnavailable) and err.code == expected
    assert SECRET_TEXT not in str(err) and "secret_tbl" not in err.detail and "permission" not in err.detail


def _denied_adapter(tmp_path, exc, *, at_connect=False):
    path, log = _db(tmp_path, [_row(1, 1)]), []

    class Cur(_Cur):
        def execute(self, sql, params=()):
            raise exc

    def connect():
        if at_connect:
            raise exc
        conn = _Conn(path, log)
        conn.cursor = lambda: Cur(conn.c.cursor(), log)
        return conn

    return SqlViewAdapter(SRC, _view(relation="activity"), Settings(state_dir=tmp_path / "state"), connect=connect,
                          dialect=SQLITE)


@pytest.mark.parametrize("at_connect", [False, True])
def test_denied_query_or_login_reports_unauthorized_everywhere(tmp_path, at_connect):
    adapter = _denied_adapter(tmp_path, _PgDenied(SECRET_TEXT) if not at_connect else _PgAuth(SECRET_TEXT),
                              at_connect=at_connect)
    [page] = _pages(adapter, _req())
    assert {c.state for c in page.coverage} == {CoverageState.unauthorized} and not page.events
    assert page.warnings[0].code == "unauthorized" and SECRET_TEXT not in page.warnings[0].message
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req().model_dump())))
    assert {c.state for c in agg.coverage} == {CoverageState.unauthorized}
    assert all(b.count is None for b in agg.buckets)
    assert asyncio.run(adapter.health()).status is HealthStatus.unauthorized
    ev = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="key:1"), _req()))
    assert ev.status is EvidenceStatus.unauthorized
