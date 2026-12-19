"""05C run control: per-subject progress (measured, unknown totals stay null), analyst pause (pending until the
worker acknowledges), resume, and budget revisions (audited, never lowering limits, never resetting spent
counters). Structural fixtures only: the 05A/05B environments (opaque tokens, a few inline rows)."""

import json

import pytest
import test_runs_single_source as single
import test_selections_api as multi
from _worker_support import KIND, queued_job, window_runner
from test_runs_single_source import API, launch

from argus.contracts import RunPlan
from argus.worker import Worker

env = single.env  # 05A: one subject, file export src-1, 3 UTC days
menv = multi.env  # 05B: selections, file export with subj-a, subj-b, subj-x over 2 UTC days


def _get(e, job, what, user="user-a", **params):
    return e.c.get(f"{API}/investigations/{job}/{what}", headers=e.h[user], params=params)


def _post(e, job, what, user="user-a", **kw):
    return e.c.post(f"{API}/investigations/{job}/{what}", headers=e.h[user], **kw)


def _patch(e, job, body, user="user-a"):
    return e.c.patch(f"{API}/investigations/{job}/budgets", json=body, headers=e.h[user])


def _usage(e, job) -> dict[str, int]:
    with e.app.state.db.transaction() as conn:
        return dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (job,)).fetchall())


def _audit(e, action, job) -> list[str]:
    with e.app.state.db.transaction() as conn:
        return [r[0] for r in conn.execute("SELECT outcome FROM audit WHERE action = ? AND object_id = ?",
                                           (action, job))]


def _planned(e) -> str:
    sel = multi.select(e, method="pasted", text="subj-a subj-b").json()
    sid = multi.scope(e, ["subj-a", "subj-b"])
    body = {"scope_id": sid, "source_ids": ["src-1"], "interval": multi.iv(0, 2), "reason": "reason-a"}
    r = e.c.post(f"{API}/selections/{sel['selection_id']}/launch", json=body,
                 headers={**e.h["user-a"], "Idempotency-Key": "k-1"})
    assert r.status_code == 201, r.json()
    return r.json()["job_id"]


# Per-subject progress ----------------------------------------------------------------------------------------

def test_per_subject_progress_is_measured_and_unknown_totals_stay_null(menv):
    e = menv
    job = _planned(e)
    before = _get(e, job, "subjects").json()
    assert before["windows_total"] is None and before["windows_without_subject_detail"] == 0
    assert [(s["subject_ref"], s["state"], s["windows_committed"], s["windows_total"], s["windows_not_committed"])
            for s in before["subjects"]] == [("subj-a", "waiting", 0, None, None), ("subj-b", "waiting", 0, None, None)]
    days = _get(e, job, "subjects/days", subject_ref="subj-a").json()["windows"]
    assert [(w["start"][:10], w["state"], w["events"]) for w in days] == [
        ("2026-01-01", "not_committed", None), ("2026-01-02", "not_committed", None)]  # gaps, never zero

    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup() and w.run_once() == job
    after = _get(e, job, "subjects").json()
    assert after["state"] == "complete" and after["windows_total"] == 2
    for s in after["subjects"]:
        assert (s["state"], s["windows_committed"], s["windows_total"], s["windows_examined"],
                s["windows_incomplete"], s["windows_not_committed"], s["events"]) == ("finished", 2, 2, 2, 0, 0, 2)
    days = _get(e, job, "subjects/days", subject_ref="subj-b").json()["windows"]
    assert [(w["start"][:10], w["state"], w["events"]) for w in days] == [
        ("2026-01-01", "examined", 1), ("2026-01-02", "examined", 1)]
    assert _get(e, job, "subjects", "user-b").status_code == 404  # not a case member


def test_windows_without_subject_detail_are_counted_not_attributed(env):
    job = launch(env).json()["job_id"]
    with env.app.state.db.transaction() as conn:
        conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, meta_json) "
                     "VALUES (?, 'src-1', '2026-01-01T00:00:00.000000+00:00', '2026-01-02T00:00:00.000000+00:00', "
                     "'2026-01-01T00:00:00.000000+00:00', ?)", (job, json.dumps({"events": 3})))
        conn.execute("UPDATE jobs SET windows_committed = 1 WHERE id = ?", (job,))
    v = _get(env, job, "subjects").json()
    assert v["windows_committed"] == 1 and v["windows_without_subject_detail"] == 1
    assert [(s["subject_ref"], s["windows_committed"], s["events"]) for s in v["subjects"]] == [("subj-a", 0, 0)]


def test_subject_rows_are_written_with_the_checkpoint_and_deleted_with_it(env):
    job = launch(env).json()["job_id"]
    assert single.worker(env).run_once() == job
    with env.app.state.db.transaction() as conn:
        rows = conn.execute("SELECT subject_ref, state, events FROM checkpoint_subjects WHERE job_id = ? "
                            "ORDER BY window_start", (job,)).fetchall()
        assert [tuple(r) for r in rows] == [("subj-a", "examined", 1), ("subj-a", "examined", 2),
                                            ("subj-a", "examined", 1)]
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (job,))  # retention purge
        assert conn.execute("SELECT count(*) FROM checkpoint_subjects WHERE job_id = ?", (job,)).fetchone()[0] == 0
    assert _get(env, job, "subjects").json()["expired"] is True


# Pause and resume --------------------------------------------------------------------------------------------

def test_pause_of_a_queued_run_is_immediate_and_resume_requeues(env):
    job = launch(env).json()["job_id"]
    r = _post(env, job, "pause")
    assert r.status_code == 200 and (r.json()["state"], r.json()["pause_requested"]) == ("paused", False)
    assert _post(env, job, "pause").status_code == 200  # idempotent
    assert _post(env, job, "pause", "user-b").status_code == 404
    r = _post(env, job, "resume")
    assert r.status_code == 200 and r.json()["state"] == "queued"
    assert (_post(env, job, "resume").status_code, _post(env, job, "resume").json()["code"]) == (
        409, "illegal_transition")
    assert single.worker(env).run_once() == job
    assert _get(env, job, "control").json()["state"] == "complete"
    assert _post(env, job, "pause").json()["code"] == "illegal_transition"
    assert _audit(env, "job.pause", job) == ["granted", "denied"] and _audit(env, "job.resume", job) == ["granted"]


def test_pause_of_a_running_run_is_pending_until_the_worker_stops_at_a_window_boundary(env):
    db = env.app.state.db
    job = queued_job(db, "run-p", kind=KIND)
    seen: list[int] = []
    pending = []

    def ask(ctx, i):
        if i == 0:
            r = _post(env, job, "pause")
            pending.append((r.status_code, r.json()["state"], r.json()["pause_requested"]))

    w = Worker(env.s, db, {KIND: window_runner(3, seen, on_window=ask)})
    assert w.startup() and w.run_once() == job
    assert pending == [(202, "running", True)]  # requested, not yet acknowledged
    c = _get(env, job, "control").json()
    assert (c["state"], c["error_code"], c["windows_committed"], c["pause_requested"]) == (
        "paused", "analyst_paused", 1, True)
    assert seen == [0] and c["can_resume"] is True

    assert _post(env, job, "resume").json()["state"] == "queued"
    w2 = Worker(env.s, db, {KIND: window_runner(3, seen)})
    w.release()
    assert w2.startup() and w2.run_once() == job
    c = _get(env, job, "control").json()
    assert (c["state"], c["windows_committed"], c["pause_requested"]) == ("complete", 3, False)
    assert seen == [0, 1, 2]  # committed windows skipped on resume
    assert _audit(env, "job.pause", job) == ["requested"]


# Budget revisions --------------------------------------------------------------------------------------------

def test_budget_revision_after_exhaustion_resumes_without_resetting_spent_counters(env):
    job = launch(env, budgets={"max_rows": 1}).json()["job_id"]
    assert _patch(env, job, {"budgets": {"max_rows": 5}, "reason": "r", "expected_revision": 0}).status_code == 200
    w = single.worker(env)
    assert w.run_once() == job  # revision 1 applies at start: max_rows 5 (4 rows needed)
    assert _get(env, job, "control").json()["state"] == "complete"

    job = launch(env, key="key-2", budgets={"max_rows": 1}).json()["job_id"]
    assert w.run_once() == job
    c = _get(env, job, "control").json()
    assert c["state"] == "partial" and c["windows_committed"] == 1
    spent = _usage(env, job)
    assert spent["rows"] == 1

    b = _get(env, job, "budgets").json()
    assert (b["original"]["max_rows"], b["current"]["max_rows"], b["revision"], b["rows_spent"]) == (1, 1, 0, 1)
    # the single-source runner counts per-source spend too (browser e2e finding; was None: not counted)
    assert b["can_revise"] is True and [(x["source_id"], x["queries"]) for x in b["sources"]] == [("src-1", 1)]
    assert b["sources"][0]["transfer_bytes"] > 0
    bad = _patch(env, job, {"budgets": {"max_rows": 0}, "reason": "r", "expected_revision": 0})
    assert (bad.status_code, bad.json()["code"]) == (422, "budget_decrease")
    same = _patch(env, job, {"budgets": {"max_rows": 1}, "reason": "r", "expected_revision": 0})
    assert (same.status_code, same.json()["code"]) == (422, "no_change")
    elapsed = _patch(env, job, {"budgets": {"max_elapsed_seconds": 9}, "reason": "r", "expected_revision": 0})
    assert elapsed.status_code == 422  # not revisable here
    r = _patch(env, job, {"budgets": {"max_rows": 10}, "reason": "reason-b", "expected_revision": 0})
    assert r.status_code == 200, r.json()
    b = r.json()
    assert (b["original"]["max_rows"], b["current"]["max_rows"], b["revision"]) == (1, 10, 1)
    assert [(x["revision"], x["actor"], x["reason"]) for x in b["revisions"]] == [(1, "user-a", "reason-b")]
    stale = _patch(env, job, {"budgets": {"max_rows": 20}, "reason": "r", "expected_revision": 0})
    assert (stale.status_code, stale.json()["code"]) == (409, "revision_stale")
    assert _usage(env, job) == spent  # a revision never resets spent counters
    assert _audit(env, "job.budget_revision", job) == ["revision 1"]

    inv = env.c.get(f"{API}/investigations/{job}", headers=env.h["user-a"]).json()
    assert inv["plan"]["budgets"]["max_rows"] == 1  # the frozen plan and its hash are unchanged
    assert inv["plan_hash"] == RunPlan.model_validate(inv["plan"]).config_hash

    assert _post(env, job, "resume").json()["state"] == "queued"
    assert w.run_once() == job
    c = _get(env, job, "control").json()
    assert (c["state"], c["windows_committed"]) == ("complete", 3)
    assert _usage(env, job)["rows"] == 4  # 1 before + 3 after: carried over, never reset
    ended = _patch(env, job, {"budgets": {"max_rows": 50}, "reason": "r", "expected_revision": 1})
    assert (ended.status_code, ended.json()["code"]) == (409, "run_ended")


def test_new_limit_below_spent_is_refused_and_running_jobs_must_pause_first(env):
    db = env.app.state.db
    job = queued_job(db, "run-b", kind=KIND)
    seen: list[int] = []
    answers = []

    def spend_and_try(ctx, i):
        ctx.spend("rows", 5)
        if i == 0:
            r = _patch(env, job, {"budgets": {"max_rows": 50}, "reason": "r", "expected_revision": 0})
            answers.append((r.status_code, r.json()["code"]))
            _post(env, job, "pause")

    w = Worker(env.s, db, {KIND: window_runner(3, seen, on_window=spend_and_try)})
    assert w.startup() and w.run_once() == job
    assert answers == [(409, "pause_first")]
    low = _patch(env, job, {"budgets": {"max_rows": 3}, "reason": "r", "expected_revision": 0})
    assert (low.status_code, low.json()["code"]) == (422, "below_spent")
    assert _patch(env, job, {"budgets": {"max_rows": 50}, "reason": "r", "expected_revision": 0}).status_code == 200

    budgets = []

    def record(ctx, i):
        budgets.append(ctx.plan.budgets.max_rows)

    _post(env, job, "resume")
    w2 = Worker(env.s, db, {KIND: window_runner(3, seen, on_window=record)})
    w.release()
    assert w2.startup() and w2.run_once() == job
    assert budgets == [50, 50]  # the worker applies the latest revision


def test_inference_budgets_are_revisable_raise_only_not_below_spent_and_read_by_the_ledger(env):
    """10C gap: a run stopped on inference_budget_exhausted resumes with more model budget."""
    from argus.inference.scheduler import JobBudget
    from argus.jobs.budgets import job_budget

    db = env.app.state.db
    job = queued_job(db, "run-i", kind=KIND)
    with db.transaction() as conn:
        conn.executemany("INSERT INTO job_usage (job_id, name, amount) VALUES (?, ?, ?)",
                         [(job, "inference_input_tokens", 60), (job, "inference_output_tokens", 40),
                          (job, "inference_requests", 3)])
    b = _get(env, job, "budgets").json()
    assert (b["tokens_spent"], b["model_requests_spent"]) == (100, 3)
    assert b["current"]["max_tokens"] is None and b["current"]["max_model_requests"] is None

    low = _patch(env, job, {"budgets": {"max_tokens": 99}, "reason": "r", "expected_revision": 0})
    assert (low.status_code, low.json()["code"], low.json()["detail"]["spent"]) == (422, "below_spent", 100)
    low = _patch(env, job, {"budgets": {"max_model_requests": 2}, "reason": "r", "expected_revision": 0})
    assert (low.status_code, low.json()["code"]) == (422, "below_spent")
    r = _patch(env, job, {"budgets": {"max_tokens": 150, "max_model_requests": 4}, "reason": "r",
                          "expected_revision": 0})
    assert r.status_code == 200, r.json()
    assert (r.json()["current"]["max_tokens"], r.json()["current"]["max_model_requests"]) == (150, 4)
    down = _patch(env, job, {"budgets": {"max_tokens": 120}, "reason": "r", "expected_revision": 1})
    assert (down.status_code, down.json()["code"]) == (422, "budget_decrease")
    assert _patch(env, job, {"budgets": {"max_tokens": 500}, "reason": "r", "expected_revision": 1}).status_code == 200
    assert _audit(env, "job.budget_revision", job) == ["revision 1", "revision 2"]

    with db.transaction() as conn:
        plan = RunPlan.model_validate_json(conn.execute("SELECT plan_json FROM jobs WHERE id = ?",
                                                        (job,)).fetchone()[0])
        assert JobBudget.from_plan(plan) == JobBudget()  # the frozen plan is unchanged
        assert job_budget(conn, job, plan) == JobBudget(tokens=500, requests=4)  # the ledger reads the latest
    usage = _get(env, job, "usage").json()["budget"]
    assert (usage["tokens"], usage["requests"], usage["tokens_remaining"], usage["requests_remaining"]) == (
        500, 4, 400, 1)

    seen_budgets = []

    def record(ctx, i):
        seen_budgets.append(JobBudget.from_plan(ctx.plan))

    w = Worker(env.s, db, {KIND: window_runner(1, [], on_window=record)})
    assert w.startup() and w.run_once() == job
    assert seen_budgets == [JobBudget(tokens=500, requests=4)]  # applied at the worker's next start


def test_model_request_budget_is_left_out_of_the_plan_hash_while_unset():
    from _worker_support import plan as make_plan

    p = make_plan("run-h")
    body = p.model_dump(mode="json", exclude={"run_id", "config_hash"})
    body["budgets"].pop("max_model_requests")
    if not p.subject_ids:
        body.pop("subject_ids")
    from argus.contracts.common import config_hash
    assert p.config_hash == config_hash(body)  # plans stored before the field keep their hash
    set_ = p.model_copy(update={"budgets": p.budgets.model_copy(update={"max_model_requests": 3}),
                                "config_hash": ""})
    assert RunPlan.model_validate(set_.model_dump()).config_hash != p.config_hash


@pytest.mark.parametrize("user", ["user-b"])
def test_budgets_and_control_refuse_non_members(env, user):
    job = launch(env).json()["job_id"]
    assert _get(env, job, "budgets", user).status_code == 404
    assert _get(env, job, "control", user).status_code == 404
    assert _patch(env, job, {"budgets": {"max_rows": 9}, "reason": "r", "expected_revision": 0}, user).status_code == 404
