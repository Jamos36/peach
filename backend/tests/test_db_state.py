from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from argus.auth import create_session, create_user
from argus.cases import create_case
from argus.db import (
    Database,
    SourceConfig,
    audit,
    get_source,
    purge_expired,
    retention_expiry,
    save_source,
    ts,
)
from argus.db import migrations as migrations_pkg

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "argus.sqlite3")
    d.migrate()
    return d


def test_migrations_apply_in_order_once(db):
    from importlib.resources import files
    names = sorted(p.name for p in files(migrations_pkg).iterdir() if p.name.endswith(".sql"))
    assert names and names[0].startswith("0001_")
    assert db.migrate() == len(names)  # re-run is a no-op returning the current version
    with db.transaction() as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]
        assert versions == list(range(1, len(names) + 1))
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_audit_holds_metadata_only(db):
    with db.transaction() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(audit)")]
    assert cols == ["id", "at", "actor", "action", "object_type", "object_id", "outcome"]
    with db.transaction() as conn:
        audit(conn, "user-a", "read", "job", "job-1", "denied", now=T0)
        assert tuple(conn.execute("SELECT at, actor FROM audit").fetchone()) == (ts(T0), "user-a")


def test_purge_expired_removes_only_expired_rows(db):
    with db.transaction() as conn:
        a = create_user(conn, "user-a", "testpass0001", {"analyst"})
        create_session(conn, a, timedelta(hours=1), now=T0)                      # expired at T0+1h
        live = create_session(conn, a, timedelta(days=30), now=T0)
        case = create_case(conn, "case-1", owner_id=a)
        conn.execute("INSERT INTO jobs (id, case_id, run_id, plan_json, plan_hash, state, created_by, "
                     "idempotency_key, request_hash, created_at, updated_at) "
                     "VALUES ('job-1', ?, 'run-1', '{}', 'h', 'draft', ?, 'k', 'r', ?, ?)", (case, a, ts(T0), ts(T0)))
        for i, exp in enumerate([T0 + timedelta(hours=1), T0 + timedelta(days=30), None]):
            conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, "
                         "expires_at) VALUES ('job-1', 'src-1', ?, ?, ?, ?)",
                         (ts(T0 + timedelta(days=i)), ts(T0 + timedelta(days=i + 1)), ts(T0),
                          ts(exp) if exp else None))
    with db.transaction() as conn:
        counts = purge_expired(conn, now=T0 + timedelta(days=1))
    assert counts["sessions"] == 1 and counts["checkpoints"] == 1
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM checkpoints").fetchone()[0] == 2
    assert live


def _cfg(**kw):
    return {"id": "src-1", "kind": "elastic", "name": "source-1", "read_only": True,
            "secret_ref": "src-1-token", "scopes": ["read"], "options": {"index": "idx-1"}, **kw}


@pytest.mark.parametrize("bad", [
    {"read_only": False},
    {"scopes": ["read", "write"]},
    {"scopes": ["indices:admin/delete"]},
    {"scopes": ["*"]},
    {"secret_ref": "../escape"},
    {"options": {"password": "testvalue1"}},
    {"options": {"api_token": "testvalue1"}},
])
def test_source_config_requires_read_only_and_secret_reference(bad):
    with pytest.raises(ValidationError):
        SourceConfig.model_validate(_cfg(**bad))


def test_source_config_roundtrip_stores_reference_not_secret(db):
    cfg = SourceConfig.model_validate(_cfg())
    with db.transaction() as conn:
        save_source(conn, cfg)
        assert get_source(conn, "src-1") == cfg
        assert conn.execute("SELECT read_only, secret_ref FROM sources").fetchone()[:] == (1, "src-1-token")


def test_retention_expiry_only_from_site_policy(db):
    with db.transaction() as conn:
        assert retention_expiry(conn, "findings", now=T0) is None  # no built-in retention period
        conn.execute("INSERT INTO retention_policies (object_type, days) VALUES ('findings', 7)")
        assert retention_expiry(conn, "findings", now=T0) == ts(T0 + timedelta(days=7))


def test_source_config_rejects_credentials_embedded_in_url_options():
    import pytest
    from pydantic import ValidationError

    from argus.db.sources import SourceConfig

    url = "https://" + "user-a" + ":" + "x" * 8 + "@search.example.invalid:9200"
    with pytest.raises(ValidationError):
        SourceConfig(id="src-1", kind="elastic", name="n", read_only=True, options={"url": url})
    assert SourceConfig(id="src-1", kind="elastic", name="n", read_only=True,
                        options={"url": "https://search.example.invalid:9200"}).options["url"]


@pytest.mark.parametrize("url", ["https://search.example.invalid:9200/?api_key=abc",
                                 "https://search.example.invalid/x?q=1",
                                 "HTTPS://search.example.invalid?x"])
def test_source_config_rejects_query_strings_on_url_options(url):
    """Query strings can carry credentials (review L-9); URL-valued options take none."""
    with pytest.raises(ValidationError):
        SourceConfig.model_validate(_cfg(options={"url": url}))


def test_link_template_may_address_records_by_query_but_not_carry_secrets():
    ok = "https://console.example.invalid/search?q={source_event_id}#/doc"
    assert SourceConfig.model_validate(_cfg(options={"link_template": ok})).options["link_template"] == ok
    with pytest.raises(ValidationError):
        SourceConfig.model_validate(_cfg(options={"link_template": ok.replace("#", "&access_token=abc#")}))
    with pytest.raises(ValidationError):
        SourceConfig.model_validate(_cfg(options={"link_template": "https://c.example.invalid/x?api_key=abc&q=1"}))


def test_older_build_refuses_a_newer_schema(tmp_path):
    import sqlite3

    import pytest

    from argus.db import Database, SchemaTooNew

    db = Database(tmp_path / "state.sqlite3")
    current = db.migrate()
    with sqlite3.connect(db.path) as conn:  # simulate a datastore migrated by a newer image
        conn.execute("INSERT INTO schema_version VALUES (?, '2099-01-01T00:00:00Z')", (current + 1,))
    with pytest.raises(SchemaTooNew) as err:
        db.migrate()
    assert err.value.applied == current + 1 and err.value.shipped == current
