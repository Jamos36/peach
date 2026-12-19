"""`from_source_config` per adapter kind: approved definition references, in-place vs staged file exports and
refusals. Structural fixtures only; no source is contacted."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from argus.adapters import elastic, file_export, rest, splunk, sql
from argus.adapters.common import DefinitionUnavailable, MappingNotApproved
from argus.contracts import Interval, SourceRequest
from argus.db import SourceConfig
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
MAPPING = {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
           "subject_field": "subj", "fields": {"resource": "res"}, "timestamp_formats": ["iso8601"],
           "timestamps_carry_offset": True, "precision": "second"}
FILE_DEF = {"format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'}, "mapping": MAPPING,
            "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
                       "max_fields": 10, "max_page_size": 50}}


@pytest.fixture
def s(tmp_path):
    (tmp_path / "config" / "sources").mkdir(parents=True)
    return Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                    import_dir=tmp_path / "exports", egress_allowlist=frozenset({"src.internal"}))


def define(s, name, content):
    (s.config_dir / "sources" / f"{name}.json").write_text(json.dumps(content))


def cfg(kind, **options):
    return SourceConfig(id="src-1", kind=kind, name="source-1", read_only=True, secret_ref="src-1-token",
                        options={"definition": "def-1", "subject_identity": "direct", **options})


@pytest.fixture
def export(tmp_path):
    p = tmp_path / "exports" / "export.csv"
    p.parent.mkdir()
    p.write_text("ts,subj,res\n2026-01-01T10:00:00+00:00,subj-a,res-1\n")
    return p


def _request(run_id):
    return SourceRequest(run_id=run_id, source_id="src-1", subject_refs=("subj-a",), fields=("resource",),
                         interval=Interval(start=T0, end=T0 + timedelta(days=1)))


def test_file_export_reads_in_place_without_copying(s, export):
    define(s, "def-1", FILE_DEF)
    a = file_export.from_source_config(cfg("file_export", path=str(export)), s, run_id="estimate-1")
    assert a.staged.path == export and not s.scratch_dir.exists()
    assert asyncio.run(a.health()).status == "ok"
    est = asyncio.run(a.estimate(_request("estimate-1")))
    assert (est.rows, est.transfer_bytes) == (None, export.stat().st_size)
    asyncio.run(a.cancel("estimate-1"))  # cleanup is a no-op for the original
    assert export.read_text().startswith("ts,subj,res")


def test_file_export_stages_a_private_copy_for_a_run(s, export):
    define(s, "def-1", FILE_DEF)
    a = file_export.from_source_config(cfg("file_export", path=str(export)), s, run_id="run-1", stage=True)
    assert a.staged.path.is_relative_to(s.scratch_dir / "run-1") and a.staged.path.read_bytes() == export.read_bytes()
    a.cleanup()
    assert not a.staged.path.exists() and export.exists()


@pytest.mark.parametrize(("options", "definition", "code"), [
    ({"path": "relative.csv"}, FILE_DEF, "path_unset"),
    ({"definition": ""}, FILE_DEF, "definition_unset"),
    ({"definition": "../x"}, FILE_DEF, "definition_invalid_name"),
    ({"definition": "def-2"}, FILE_DEF, "definition_missing"),
    ({}, {"format": FILE_DEF["format"]}, "definition_invalid"),
])
def test_file_export_definition_refusals(s, export, options, definition, code):
    define(s, "def-1", definition)
    with pytest.raises(DefinitionUnavailable) as err:
        file_export.from_source_config(cfg("file_export", **{"path": str(export), **options}), s)
    assert err.value.code == code


def test_file_export_path_must_stay_inside_import_dir(s, export, tmp_path):
    define(s, "def-1", FILE_DEF)
    outside = tmp_path / "elsewhere.csv"
    outside.write_text(export.read_text())
    (export.parent / "link.csv").symlink_to(outside)
    (export.parent / "sub").mkdir()
    for path in (outside, export.parent / "link.csv", export.parent / ".." / "elsewhere.csv"):
        for stage in (False, True):
            with pytest.raises(DefinitionUnavailable) as err:
                file_export.from_source_config(cfg("file_export", path=str(path)), s, run_id="run-1", stage=stage)
            assert err.value.code == "path_outside_import_dir"
    with pytest.raises(file_export.FileRejected) as rej:
        file_export.from_source_config(cfg("file_export", path=str(export.parent / "sub")), s)
    assert rej.value.reason == "not_a_regular_file"
    with pytest.raises(file_export.FileRejected) as rej:
        file_export.from_source_config(cfg("file_export", path=str(export.parent / "absent.csv")), s)
    assert rej.value.reason == "file_unavailable"
    # a symlink inside the root to a file inside the root is fine (it resolves inside)
    (export.parent / "alias.csv").symlink_to(export)
    a = file_export.from_source_config(cfg("file_export", path=str(export.parent / "alias.csv")), s)
    assert a.staged.path == export


def test_file_export_refused_while_import_dir_unset(s, export):
    define(s, "def-1", FILE_DEF)
    with pytest.raises(DefinitionUnavailable) as err:
        file_export.from_source_config(cfg("file_export", path=str(export)), s.model_copy(update={"import_dir": None}))
    assert err.value.code == "import_dir_unset"


def test_file_export_staging_checks_quota_callable(s, export):
    define(s, "def-1", FILE_DEF)
    calls = []
    file_export.from_source_config(cfg("file_export", path=str(export)), s, run_id="run-1", stage=True,
                                   quota_check=lambda: calls.append(1))
    assert calls


def test_unapproved_mapping_is_refused(s, export):
    define(s, "def-1", {**FILE_DEF, "mapping": {**MAPPING, "approved": False, "approved_by": None}})
    with pytest.raises(MappingNotApproved):
        file_export.from_source_config(cfg("file_export", path=str(export)), s)


ELASTIC_OPTS = {"url": "https://src.internal:9200", "flavor": "elasticsearch", "index": "idx-1", "scheme": "apikey",
                "page_size": 100, "pit_keep_alive_seconds": 60, "timeout_seconds": 10, "max_buckets": 100,
                "max_bucket_pages": 10}
SPLUNK_OPTS = {"url": "https://src.internal:8089", "page_size": 100, "max_results": 1000, "result_limit": 1000,
               "poll_interval_seconds": 1, "poll_timeout_seconds": 10, "job_ttl_seconds": 60, "timeout_seconds": 10}
SQL_OPTS = {"host": "src.internal", "port": 5432, "database": "db1", "user": "reader-1", "connect_timeout_seconds": 5,
            "statement_timeout_seconds": 30}
REST_DEF = {"id": "conn-1", "version": "1", "approved": True, "approved_by": "reviewer-1",
            "base_url": "https://src.internal/api", "auth": {"kind": "bearer"}, "health_path": "/health",
            "events_path": "/events", "params": {"subject_param": "s", "subject_style": "repeat",
                                                 "start_param": "from", "end_param": "to", "time_format": "iso8601"},
            "items_path": "items", "pagination": {"style": "offset", "page_size_param": "n", "offset_param": "o"},
            "page_size": 100, "max_pages": 10, "mapping": MAPPING,
            "rate_limit": {"requests_per_second": 1, "burst": 1},
            "timeouts": {"connect_seconds": 1, "read_seconds": 1},
            "retry": {"max_attempts": 1, "backoff_initial_seconds": 1, "backoff_max_seconds": 1,
                      "retry_after_cap_seconds": 0}}


@pytest.mark.parametrize(("module", "kind", "options", "definition", "cls"), [
    (elastic, "elastic", ELASTIC_OPTS, {"mapping": MAPPING}, "ElasticAdapter"),
    (splunk, "splunk", SPLUNK_OPTS, {"mapping": MAPPING, "search": {
        "id": "search-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "search": "index=idx1"}},
     "SplunkAdapter"),
    (sql, "sql", SQL_OPTS, {"dialect": "postgres", "relation": "v_events", "mapping": MAPPING,
                            "tiebreaker_column": "eid", "max_page_size": 100}, "SqlViewAdapter"),
    (rest, "rest", {}, REST_DEF, "RestAdapter"),
])
def test_other_kinds_build_from_definition_with_core_options_removed(s, module, kind, options, definition, cls):
    define(s, "def-1", definition)
    adapter = module.from_source_config(cfg(kind, link_template="https://v.internal/{raw_locator}", **options), s,
                                        run_id="run-1", stage=True)
    assert type(adapter).__name__ == cls
    with pytest.raises(DefinitionUnavailable):
        module.from_source_config(cfg(kind, definition="def-9", **options), s)


def test_file_export_declared_period_comes_from_the_definition(s, export):
    from argus.contracts import CoverageState

    define(s, "def-1", FILE_DEF | {"covered_from": "2026-01-02T00:00:00Z", "covered_to": "2026-01-05T00:00:00Z"})
    a = file_export.from_source_config(cfg("file_export", path=str(export)), s, run_id="run-1", stage=True)
    assert (a.covered_from, a.covered_to) == (T0 + timedelta(days=1), T0 + timedelta(days=4))

    async def pages():
        return [p async for p in a.stream_pages(_request("run-1"))]

    (page,) = asyncio.run(pages())
    assert {(c.state, c.reason) for c in page.coverage} == {(CoverageState.absent, "outside_export_period")}
    define(s, "def-1", FILE_DEF | {"covered_from": "2026-01-05T00:00:00Z", "covered_to": "2026-01-02T00:00:00Z"})
    with pytest.raises(DefinitionUnavailable) as err:
        file_export.from_source_config(cfg("file_export", path=str(export)), s)
    assert err.value.code == "definition_invalid"


def test_file_export_unreadable_binds_as_unauthorized(s, export):
    import os

    from argus.contracts import CoverageState

    define(s, "def-1", FILE_DEF)
    export.chmod(0)
    if os.access(export, os.R_OK):
        pytest.skip("running with privileges that bypass file permissions")
    for stage in (False, True):
        a = file_export.from_source_config(cfg("file_export", path=str(export)), s, run_id="run-1", stage=stage)
        assert isinstance(a.staged, file_export.UnreadableFile) and asyncio.run(a.health()).status == "unauthorized"

        async def pages(adapter=a):
            return [p async for p in adapter.stream_pages(_request("run-1"))]

        assert {c.state for p in asyncio.run(pages()) for c in p.coverage} == {CoverageState.unauthorized}
    export.chmod(0o600)


def test_splunk_and_rest_declared_retention_come_from_the_definition(s):
    sp = {"mapping": MAPPING, "retention_days": 90, "search": {
        "id": "search-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "search": "index=idx1"}}
    define(s, "def-1", sp)
    a = splunk.from_source_config(cfg("splunk", **SPLUNK_OPTS), s)
    assert a.retention_days == 90 and a.capabilities().retention_start is not None
    define(s, "def-1", REST_DEF | {"retention_days": 30})
    r = rest.from_source_config(cfg("rest"), s)
    assert r.capabilities().retention_start is not None
    define(s, "def-1", REST_DEF)
    assert rest.from_source_config(cfg("rest"), s).capabilities().retention_start is None
