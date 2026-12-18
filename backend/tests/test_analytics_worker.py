"""06A in a job: pipeline windows -> scratch features (with process names) -> deviations stored job-scoped ->
GET /investigations/{id}/deviations for case members only; expiry with checkpoints. Structural fixtures only."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.analytics import AnalyticsConfig, Feature, Label, with_analysis
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import create_case
from argus.contracts import (
    CoverageRecord,
    CoverageState,
    JobState,
    NormalizedEvent,
    Page,
    PageCounts,
    RunPlan,
)
from argus.jobs import create_job, set_state
from argus.pipeline import KIND, SourceBinding, read_features, run
from argus.settings import Settings
from argus.worker import Runner, Worker

T0 = datetime(2026, 1, 5, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
PROV = {"adapter": "fake", "adapter_version": "0", "retrieved_at": T0.isoformat()}
CONFIG = AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days",
                         command_families={"family-1": ("app-1",)}, command_families_version="map-v1")


def ev(day: int, proc: str | None, n: int = 0) -> NormalizedEvent:
    return NormalizedEvent.model_validate({
        "source_id": "src-1", "timestamp": (T0 + day * DAY + timedelta(minutes=n)).isoformat(),
        "timestamp_precision": "second", "subject_ref": "subj-a", "resource": "res-1", "action": "act-1",
        "process": None if proc is None else {"name": proc}, "mapping_version": "map-1:1", "provenance": PROV})


EVENTS = [ev(0, "app-1"), ev(1, "app-1"), ev(1, "app-2", 1), ev(2, None), ev(3, "app-9"), ev(3, "app-1", 1)]


class Adapter:
    async def stream_pages(self, request):
        rows = tuple(e for e in EVENTS if request.interval.contains(e.timestamp))
        yield Page(events=rows, counts=PageCounts(returned=len(rows), rejected=0), resumable=True, truncated=False,
                   coverage=(CoverageRecord(source_id="src-1", subject_ref="subj-a", interval=request.interval,
                                            stage="retrieval", state=CoverageState.examined),))

    async def cancel(self, run_id):
        pass


@pytest.fixture
def env(tmp_path):
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", worker_in_process=False,
                 enabled_modules=frozenset({"analytics"}),  # 21B-M1: analytics routes are module-gated
                 scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    e = type("Env", (), {})()
    e.s, e.app, e.db, e.c, e.h = s, app, app.state.db, TestClient(app), {}
    with e.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name in ("user-a", "user-b"):
            uid = create_user(conn, name, "testpass0001", {"analyst"})
            e.h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
            if name == "user-a":
                e.uid = uid
        e.case = create_case(conn, "case-1", owner_id=e.uid)
    return e


def job(e, run_id: str, modules=("core", "analytics")) -> str:
    plan = RunPlan(run_id=run_id, purpose="purpose-a", actor="user-a", scope_ref="scope-1", subject_ids=("subj-a",),
                   interval={"start": T0, "end": T0 + 5 * DAY}, source_ids=("src-1",), modules=modules,
                   analysis_mode="survey", test=True)
    with e.db.transaction() as conn:
        row, _ = create_job(conn, e.case, plan, e.uid, f"key-{run_id}", kind=KIND)
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)
    return row["id"]


def work(e, config, seen=None):
    def base(ctx):
        out = run(ctx, e.s, lambda c, src: SourceBinding(Adapter(), ("subj-a",), ("resource", "action")))
        if seen is not None:
            seen.append(read_features(ctx))
        return out

    if not hasattr(e, "worker"):
        e.worker = Worker(e.s, e.db, {})
        assert e.worker.startup()
    e.worker.runners = {KIND: with_analysis(Runner(run=base), lambda: config, e.db)}
    e.worker.run_once()


def get(e, job_id, user="user-a", **params):
    return e.c.get(f"{API}/investigations/{job_id}/deviations", params=params, headers=e.h[user])


def test_job_stores_deviations_with_provenance_and_members_read_them(env):
    e = env
    job_id, seen = job(e, "run-1"), []
    work(e, CONFIG, seen)
    procs = seen[0].process_days
    key = seen[0].application_key  # keyed digests, never names (D-019, 21A-D1)
    assert sorted(procs.filter(procs["window_start"] == T0 + DAY)["process_name"].to_list()) == sorted(
        [key("app-1"), key("app-2")])
    assert not [n for n in procs["process_name"].to_list() if "app-1" in n or "app-2" in n]
    r = get(e, job_id)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["run"]["lookback_days"] == 7
    assert body["run"]["command_families_version"] == "map-v1"
    assert body["total"] == len(body["deviations"]) > 0
    ev3 = get(e, job_id, feature="events").json()["deviations"][3]
    assert ev3["source_ids"] == ["src-1"] and ev3["numerator"] == 2 and ev3["denominator"] == 1
    assert ev3["baseline"]["period"] == {"start": "2026-01-01T00:00:00Z", "end": "2026-01-08T00:00:00Z"}
    assert ev3["baseline"]["support"] == 3 and ev3["label"] == Label.flat_baseline  # history 1, 2, 1 -> MAD 0
    fam = get(e, job_id, feature=Feature.command_family_events.value).json()["deviations"]
    assert {(d["period"]["start"][:10], d["key"], d["numerator"]) for d in fam} >= {
        ("2026-01-08", "family-1", 1), ("2026-01-08", "unclassified", 1), ("2026-01-07", "family-1", 0)}
    new = get(e, job_id, feature="new_applications").json()["deviations"]
    assert [d["numerator"] for d in new[:4]] == [None, 1, 0, 1]  # cold start, app-2, none, app-9
    page = get(e, job_id, limit=2, offset=1).json()
    assert page["total"] == body["total"] and len(page["deviations"]) == 2
    assert page["deviations"][0] == body["deviations"][1]
    assert get(e, job_id, user="user-b").status_code == 404  # not a case member
    assert not any((e.s.scratch_dir / "run-1").glob("**/*.parquet"))  # features expired with scratch


def test_plan_without_analytics_or_without_config_stores_nothing(env):
    e = env
    plain = job(e, "run-2", modules=("core",))
    work(e, CONFIG)
    assert get(e, plain).json() == {"job_id": plain, "state": "not_run", "run": None, "total": 0, "offset": 0,
                                    "deviations": []}
    unset = job(e, "run-3")
    work(e, None)
    body = get(e, unset).json()
    assert body["state"] == "config_unset" and body["deviations"] == []


def test_deviations_expire_with_the_checkpoints(env):
    e = env
    job_id = job(e, "run-4")
    work(e, CONFIG)
    assert get(e, job_id).json()["total"] > 0
    with e.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (job_id,))
        assert conn.execute("SELECT count(*) FROM analytics_deviations").fetchone()[0] == 0
    body = get(e, job_id).json()
    assert body["state"] == "expired" and body["deviations"] == []
