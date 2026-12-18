"""Worker run outcomes and cancellation (01D)."""

from datetime import timedelta

import pytest
from _worker_support import (
    KIND,
    Clock,
    audit_count,
    job,
    make_db,
    queued_job,
    requeue,
    settings,
    window,
    window_runner,
)
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import add_member
from argus.jobs import cancel_job
from argus.worker import BudgetExhausted, JobFailed, Outcome, Runner, Worker


def _worker(s, db, runner, **kw):
    return Worker(s, db, runners={KIND: runner}, clock=Clock(), **kw)


def _released(row):
    return row["lease_owner"] is None and row["lease_expires_at"] is None


def test_complete_run_commits_windows_and_cleans_up(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    seen = []
    w = _worker(s, db, window_runner(3, seen, total=True))
    assert w.startup()
    assert w.run_once() == job_id
    row = job(db, job_id)
    assert row["state"] == "complete" and row["windows_committed"] == 3 and row["windows_total"] == 3
    assert row["error_code"] is None
    assert row["reason"] == "3 of 3 windows committed"
    assert _released(row) and not (s.scratch_dir / "run-1").exists()
    assert seen == [0, 1, 2] and audit_count(db, "job.claim", job_id) == 1
    assert w.run_once() is None  # nothing left to claim


def test_cancel_running_job_releases_lease_cleans_scratch_and_reports_measured_progress(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    observed = {}

    def on_window(ctx, i):
        if i == 2:
            observed["scratch_during_run"] = ctx.scratch_dir.is_dir()
            observed["mode"] = ctx.scratch_dir.stat().st_mode & 0o777
            with db.transaction() as conn:
                row, pending = cancel_job(conn, job_id)
            observed["pending"] = pending and row["state"] == "running"

    seen = []
    w = _worker(s, db, window_runner(10, seen, on_window))
    assert w.startup()
    w.run_once()
    row = job(db, job_id)
    assert observed == {"scratch_during_run": True, "mode": 0o700, "pending": True}
    assert row["state"] == "cancelled" and row["windows_committed"] == 3 and seen == [0, 1, 2]
    assert row["reason"] == "cancelled after 3 of unknown windows committed"  # no invented total
    assert _released(row) and not (s.scratch_dir / "run-1").exists()


def test_failed_runner_is_failed_with_code_not_complete(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    a, b, c = queued_job(db, "run-a"), queued_job(db, "run-b"), queued_job(db, "run-c")

    def fail(ctx):
        raise JobFailed("source_unavailable") if ctx.run_id == "run-a" else RuntimeError("boom")

    w = _worker(s, db, Runner(run=fail))
    w.startup()
    w.run_once(), w.run_once()
    assert (job(db, a)["state"], job(db, a)["error_code"]) == ("failed", "source_unavailable")
    assert (job(db, b)["state"], job(db, b)["error_code"]) == ("failed", "runner_error")
    assert job(db, b)["reason"] == "failed (runner_error) after 0 of unknown windows committed"

    w.runners = {KIND: Runner(run=lambda ctx: None)}  # no outcome is not completion
    w.run_once()
    assert (job(db, c)["state"], job(db, c)["error_code"]) == ("failed", "invalid_outcome")


def test_budget_stop_is_partial_with_committed_windows_and_paused_without(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    some, none_ = queued_job(db, "run-a"), queued_job(db, "run-b")

    def on_window(ctx, i):
        if ctx.run_id == "run-b" or i == 2:
            raise BudgetExhausted

    w = _worker(s, db, window_runner(5, [], on_window))
    w.startup()
    w.run_once(), w.run_once()
    row = job(db, some)
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("partial", "budget_exhausted", 2)
    assert row["reason"] == "stopped (budget_exhausted); 2 of unknown windows committed"
    assert (job(db, none_)["state"], job(db, none_)["error_code"]) == ("paused", "budget_exhausted")


def test_runner_partial_outcome_is_kept_only_with_committed_windows(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    some, none_ = queued_job(db, "run-a"), queued_job(db, "run-b")

    def run(ctx):
        if ctx.run_id == "run-a":
            ctx.commit_window(window(0), {"rows": 1})
        return Outcome.partial("truncated by source")

    w = _worker(s, db, Runner(run=run, needs_scratch=False))
    w.startup()
    w.run_once(), w.run_once()
    assert job(db, some)["state"] == "partial"
    assert job(db, some)["reason"] == "truncated by source; 1 of unknown windows committed"
    assert job(db, none_)["state"] == "paused"  # nothing to keep: never reported as a result


def test_resume_does_not_reset_spent_budget(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    spent = []

    def run(ctx):
        spent.append(ctx.spend("queries", 2))
        raise BudgetExhausted

    w = _worker(s, db, Runner(run=run, needs_scratch=False))
    w.startup()
    w.run_once()
    requeue(db, job_id)
    w.run_once()
    assert spent == [2, 4] and job(db, job_id)["attempt"] == 2


# API ---------------------------------------------------------------------------------------------------

@pytest.fixture
def api(tmp_path):
    s = settings(tmp_path)
    app = create_app(s)
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        a = create_user(conn, "user-a", "testpass0001", {"analyst"})
        b = create_user(conn, "user-b", "testpass0001", {"analyst"})
        ha = {"Authorization": f"Bearer {create_session(conn, a, timedelta(hours=1))}"}
        hb = {"Authorization": f"Bearer {create_session(conn, b, timedelta(hours=1))}"}
    c = TestClient(app)
    case = c.post("/api/v1/cases", json={"title": "case-1"}, headers=ha).json()["case_id"]
    return c, ha, hb, case, s, app.state.db


def _queued(c, h, case, run_id="run-1"):
    p = {"run_id": run_id, "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
         "interval": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
         "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}
    job_id = c.post("/api/v1/investigations", json={"case_id": case, "plan": p},
                    headers={**h, "Idempotency-Key": run_id}).json()["job_id"]
    for target in ("estimated", "queued"):
        assert c.post(f"/api/v1/investigations/{job_id}/transitions", json={"target": target},
                      headers=h).status_code == 200
    return job_id


def test_cancel_queued_job_needs_no_worker_and_is_idempotent(api):
    c, h, _, case, _, db = api
    job_id = _queued(c, h, case)
    first = c.post(f"/api/v1/investigations/{job_id}/cancel", headers=h)
    again = c.post(f"/api/v1/investigations/{job_id}/cancel", headers=h)
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    body = first.json()
    assert body["state"] == "cancelled" and body["reason"] == "cancelled before start"
    assert body["cancel_requested"] is True and audit_count(db, "job.cancel", job_id) == 2


def test_cancel_is_scope_checked(api):
    c, h, hb, case, _, db = api
    job_id = _queued(c, h, case)
    r = c.post(f"/api/v1/investigations/{job_id}/cancel", headers=hb)
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    assert job(db, job_id)["state"] == "queued"
    with db.transaction() as conn:
        add_member(conn, case, conn.execute("SELECT id FROM users WHERE username='user-b'").fetchone()[0])
    assert c.post(f"/api/v1/investigations/{job_id}/cancel", headers=hb).status_code == 200


def test_cancel_running_job_through_api_returns_202_then_worker_cancels(api):
    c, h, _, case, s, db = api
    job_id = _queued(c, h, case)
    responses = []

    def on_window(ctx, i):
        if i == 1:
            responses.append(c.post(f"/api/v1/investigations/{job_id}/cancel", headers=h))

    w = Worker(s, db, runners={"investigation": window_runner(5, [], on_window)})
    w.startup()
    w.run_once()
    assert responses[0].status_code == 202
    assert responses[0].json()["state"] == "running" and responses[0].json()["cancel_requested"] is True
    body = c.get(f"/api/v1/investigations/{job_id}", headers=h).json()
    assert body["state"] == "cancelled" and body["windows_committed"] == 2
    assert body["reason"] == "cancelled after 2 of unknown windows committed"
    again = c.post(f"/api/v1/investigations/{job_id}/cancel", headers=h)
    assert again.status_code == 200 and again.json()["state"] == "cancelled"


def test_cancel_complete_job_is_illegal(api):
    c, h, _, case, s, db = api
    job_id = _queued(c, h, case)
    w = Worker(s, db, runners={"investigation": window_runner(1, [])})
    w.startup()
    w.run_once()
    r = c.post(f"/api/v1/investigations/{job_id}/cancel", headers=h)
    assert r.status_code == 409 and r.json()["code"] == "illegal_transition"


def test_worker_owned_states_cannot_be_set_through_transitions(api):
    c, h, _, case, _, db = api
    job_id = _queued(c, h, case)
    url = f"/api/v1/investigations/{job_id}/transitions"
    r = c.post(url, json={"target": "running"}, headers=h)
    assert r.status_code == 409 and r.json()["code"] == "worker_owned_state"
    for target in ("complete", "failed"):  # also not reachable from queued
        r = c.post(url, json={"target": target}, headers=h)
        assert r.status_code == 409 and r.json()["code"] == "illegal_transition"
    assert job(db, job_id)["state"] == "queued"
    r = c.post(url, json={"target": "cancelled"}, headers=h)
    assert r.status_code == 200 and r.json()["state"] == "cancelled"


def test_run_id_is_chosen_by_the_server(api):
    """Client run ids are ignored, so they cannot collide with or probe other cases' runs (review L-6)."""
    c, h, _, case, _, _ = api
    first = _queued(c, h, case, "run-1")
    p = {"run_id": "run-1", "purpose": "purpose-b", "actor": "user-a", "scope_ref": "scope-1",
         "interval": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
         "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}
    r = c.post("/api/v1/investigations", json={"case_id": case, "plan": p}, headers={**h, "Idempotency-Key": "k2"})
    assert r.status_code == 201
    run_ids = {c.get(f"/api/v1/investigations/{first}", headers=h).json()["run_id"], r.json()["run_id"]}
    assert len(run_ids) == 2 and "run-1" not in run_ids
    again = c.post("/api/v1/investigations", json={"case_id": case, "plan": p}, headers={**h, "Idempotency-Key": "k2"})
    assert again.status_code == 200 and again.json()["run_id"] == r.json()["run_id"]
    p["run_id"] = "../x"
    r = c.post("/api/v1/investigations", json={"case_id": case, "plan": p}, headers={**h, "Idempotency-Key": "k3"})
    assert r.status_code == 422
