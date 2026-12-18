"""03D driver verification against throwaway local databases. Skipped unless a DSN is given:

    ARGUS_TEST_PG_DSN="host=... port=... dbname=... user=... password=..."
    ARGUS_TEST_MYSQL_DSN="host=... port=... dbname=... user=... password=..."

The login needs CREATE/DROP on a scratch database: the test creates one table of opaque structural rows,
checks native counts against streamed counts, keyset paging over duplicate timestamps and read-only sessions,
then drops the table. Never point these at a real source.
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest

from argus.adapters.file_export import FieldMapping
from argus.adapters.sql import DIALECTS, ApprovedView, SqlViewAdapter, check_view
from argus.contracts import AggregateRequest, CoverageState, HealthStatus, Interval, SourceRequest
from argus.db import SourceConfig
from argus.settings import Settings

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)
TABLE = "argus_it_activity"
# id, minutes after T0, subject: five rows share one timestamp to exercise the keyset tiebreaker
ROWS = [(i, 5, "subj-a") for i in (4, 2, 5, 1, 3)] + [
    (6, 1, "subj-a"),
    (7, 9, "subj-b"),
    (8, 60 * 25, "subj-a"),
    (9, 60 * 72, "subj-a"),
]
EXPECTED_A = 7  # subj-a rows inside [T0, T0 + 2 days)

CASES = {
    "postgres": ("ARGUS_TEST_PG_DSN", "TIMESTAMPTZ", "VARCHAR(32)"),
    "mysql": ("ARGUS_TEST_MYSQL_DSN", "DATETIME(6)", "VARCHAR(32)"),
}


def _dsn(env):
    return dict(part.split("=", 1) for part in os.environ[env].split())


def _admin(dialect, dsn):
    drv = DIALECTS[dialect].load_driver()
    if isinstance(drv, str):
        pytest.skip(drv)
    if dialect == "postgres":
        return drv.connect(
            host=dsn["host"],
            port=int(dsn["port"]),
            dbname=dsn["dbname"],
            user=dsn["user"],
            password=dsn["password"],
            autocommit=True,
        )
    return drv.connect(
        host=dsn["host"],
        port=int(dsn["port"]),
        database=dsn["dbname"],
        user=dsn["user"],
        password=dsn["password"],
        autocommit=True,
    )


@pytest.fixture(params=sorted(CASES))
def env(request, tmp_path):
    dialect = request.param
    var, ts_type, text = CASES[dialect]
    if not os.environ.get(var):
        pytest.skip(f"{var} not set")
    dsn = _dsn(var)
    admin = _admin(dialect, dsn)
    cur = admin.cursor()
    cur.execute(f"DROP TABLE IF EXISTS {TABLE}")
    cur.execute(
        f"CREATE TABLE {TABLE} (id INTEGER PRIMARY KEY, ts {ts_type} NOT NULL, subj {text}, "
        f"res {text}, act {text})"
    )
    naive = dialect == "mysql"  # DATETIME has no zone; the mapping declares UTC wall-clock
    for i, minutes, subj in ROWS:
        ts = T0 + timedelta(minutes=minutes)
        cur.execute(
            f"INSERT INTO {TABLE} VALUES (%s, %s, %s, %s, %s)",
            (i, ts.replace(tzinfo=None) if naive else ts, subj, "res-1", "act-1"),
        )
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "sql-it").write_text(dsn["password"], encoding="utf-8")
    source = SourceConfig(
        id="src-1",
        kind="sql",
        name="src-1",
        read_only=True,
        secret_ref="sql-it",
        options={
            "host": dsn["host"],
            "port": int(dsn["port"]),
            "database": dsn["dbname"],
            "user": dsn["user"],
            "connect_timeout_seconds": 5,
            "statement_timeout_seconds": 1,
        },
    )
    mapping = FieldMapping(
        id="it-map",
        version="1",
        approved=True,
        approved_by="reviewer-1",
        timestamp_field="ts",
        subject_field="subj",
        fields={"resource": "res", "action": "act"},
        timestamp_formats=("iso8601",),
        precision="microsecond",
        **({"timezone": "UTC"} if naive else {"timestamps_carry_offset": True}),
    )
    view = ApprovedView(
        dialect=dialect, relation=TABLE, mapping=mapping, tiebreaker_column="id", max_page_size=2
    )
    settings = Settings(
        secrets_dir=secrets,
        egress_allowlist=frozenset({dsn["host"]}),
        egress_http_allowlist=frozenset({dsn["host"]}),
    )
    yield SqlViewAdapter(source, view, settings)
    cur.execute(f"DROP TABLE IF EXISTS {TABLE}")
    admin.close()


def _req(**kw):
    data = {
        "run_id": "run-1",
        "source_id": "src-1",
        "subject_refs": ("subj-a",),
        "fields": ("resource",),
        "interval": Interval(start=T0, end=T0 + timedelta(days=2)),
    }
    return SourceRequest(**(data | kw))


def _stream(adapter, req):
    async def go():
        return [p async for p in adapter.stream_pages(req)]

    return asyncio.run(go())


def test_view_columns_and_health(env):
    assert check_view(env.view, env.session).ok
    assert asyncio.run(env.health()).status is HealthStatus.ok


def test_native_count_matches_streamed_count_with_duplicate_timestamps(env):
    est = asyncio.run(env.estimate(_req()))
    pages = _stream(env, _req())
    ids = [e.source_event_id for p in pages for e in p.events]
    assert est.rows == len(ids) == EXPECTED_A
    assert ids == ["6", "1", "2", "3", "4", "5", "8"]
    assert pages[-1].coverage[0].state is CoverageState.examined
    resumed = _stream(env, _req(cursor=pages[0].next_cursor))
    assert [e.source_event_id for p in resumed for e in p.events] == ids[2:]


def test_aggregate_matches_native_count(env):
    res = asyncio.run(env.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump())))
    assert [b.count for b in res.buckets] == [6, 1, 1, 0]
    assert sum(b.count for b in res.buckets if b.key == (("subject_ref", "subj-a"),)) == EXPECTED_A


def test_adapter_session_refuses_writes(env):
    conn = env.session.connect()
    try:
        cur = conn.cursor()
        if env.dialect.begin:
            cur.execute(env.dialect.begin)
        with pytest.raises(Exception, match="(?i)read.only"):
            cur.execute(
                f"INSERT INTO {TABLE} VALUES (%s, %s, %s, %s, %s)",
                (99, T0.replace(tzinfo=None), "subj-a", "res-1", "act-1"),
            )
    finally:
        conn.rollback()
        conn.close()
    assert asyncio.run(env.estimate(_req())).rows == EXPECTED_A


def test_statement_timeout_applies(env):
    conn = env.session.connect()
    try:
        cur = conn.cursor()
        if env.dialect.name == "postgres":
            with pytest.raises(Exception, match="(?i)statement timeout"):
                cur.execute("SELECT pg_sleep(3)")
        else:
            # MySQL max_execution_time interrupts a SELECT: SLEEP returns 1 or the statement errors.
            try:
                cur.execute("SELECT SLEEP(3)")
                assert cur.fetchone()[0] == 1
            except env.dialect.load_driver().Error as e:
                assert "maximum statement execution time" in str(e).lower()
    finally:
        conn.rollback()
        conn.close()
