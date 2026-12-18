"""21A acceptance: concurrent access.

Two analysts in separate cases work at the same time against one deployment while an approver approves their
scopes and the worker runs in its own thread: each requests a scope, launches its selection twice at once with the
same Idempotency-Key (one run), polls progress while the worker runs, then reviews and keeps a finding twice at
once with the same key (one finding). Nothing crosses cases: every view of one analyst holds only that case's
subjects, the other's ids answer 404, and source status lists only the caller's investigations.

Structural fixtures only (see _acceptance_world)."""

import json
import threading
import time
from contextlib import contextmanager

import pytest
from _acceptance_world import DAYS, SUBJECTS, build, expected, interval

from argus.api import discovery_routes as discovery_api
from argus.api import selections as selections_api

pytestmark = pytest.mark.acceptance

SIDES = {"user-a": SUBJECTS[:2], "user-b": SUBJECTS[2:]}


def _parallel(fns: dict) -> dict:
    """Run each callable in its own thread, started together; results (or exceptions) by key."""
    out, start = {}, threading.Barrier(len(fns), timeout=30)

    def run(key, fn):
        start.wait()
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001 - asserted by the caller
            out[key] = e

    threads = [threading.Thread(target=run, args=kv) for kv in fns.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not any(t.is_alive() for t in threads)
    return out


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    w = build(tmp_path_factory.mktemp("concurrent"))
    w.sides = {u: {"subjects": subj} for u, subj in SIDES.items()}

    def request_scope(user):
        s = w.sides[user]
        s["case"] = w.case(user, f"case-{user}")
        s["scope"] = w.scope(user, s["case"], subjects=s["subjects"], approver=None)
        s["selection"] = w.ok("POST", f"/cases/{s['case']}/selections", user, json={
            "method": "pasted", "text": " ".join(s["subjects"])})["selection_id"]
        return s["scope"]

    def approver():
        approved, deadline = set(), time.monotonic() + 60
        while len(approved) < 2 and time.monotonic() < deadline:
            for s in w.sides.values():
                if "scope" in s and s["scope"] not in approved:
                    r = w.call("POST", f"/cases/{s['case']}/scopes/{s['scope']}/approve", "approver-1")
                    assert r.status_code == 200, r.text
                    approved.add(s["scope"])
            time.sleep(0.01)
        return approved

    out = _parallel({"user-a": lambda: request_scope("user-a"), "user-b": lambda: request_scope("user-b"),
                     "approver": approver})
    assert not [v for v in out.values() if isinstance(v, Exception)], out
    assert out["approver"] == {s["scope"] for s in w.sides.values()}

    worker = w.new_worker(instance_id="worker-1")
    worker.start_thread()
    def launch(u):
        s = w.sides[u]
        return w.call("POST", f"/selections/{s['selection']}/launch", u, headers={"Idempotency-Key": f"k-{u}"},
                      json={"scope_id": s["scope"], "source_ids": ["src-1"], "interval": interval(),
                            "reason": "reason-a", "analysis_mode": "exhaustive"})

    w.launches = _parallel({(u, i): (lambda u=u: launch(u)) for u in SIDES for i in range(2)})
    for u in SIDES:
        (w.sides[u]["job"],) = {r.json()["job_id"] for r in (w.launches[(u, 0)], w.launches[(u, 1)])
                                if r.status_code in (200, 201)}
    w.polls = {u: [] for u in SIDES}
    try:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            states = {}
            for u in SIDES:
                job = w.sides[u]["job"]
                p = w.get(f"/investigations/{job}/progress", u)
                w.polls[u].append((p["state"], p["windows_committed"]))
                states[u] = p["state"]
            if all(s == "complete" for s in states.values()):
                break
            time.sleep(0.05)
    finally:
        worker.stop(timeout=30)
    return w


def test_concurrent_identical_launches_make_one_run_each(world):
    w = world
    for u in SIDES:
        codes = sorted(w.launches[(u, i)].status_code for i in range(2))
        assert codes == [200, 201], codes  # one run; the replay answers it (21A-D2)
    assert w.count("SELECT count(*) FROM jobs") == 2
    for u in SIDES:
        assert w.count("SELECT count(*) FROM audit WHERE action = 'job.claim' AND object_id = ?",
                       w.sides[u]["job"]) == 1


def test_progress_seen_during_the_run_is_monotonic_and_truthful(world):
    w = world
    for u, polls in world.polls.items():
        assert polls[-1] == ("complete", DAYS)
        committed = [c for _, c in polls]
        assert committed == sorted(committed) and all(0 <= c <= DAYS for c in committed)
        assert {s for s, _ in polls} <= {"queued", "running", "complete"}
        tl = w.get(f"/investigations/{w.sides[u]['job']}/timeline", u)["days"]
        assert [d["events"] for d in tl] == [expected(SIDES[u], d) for d in range(DAYS)]


def _keep(w, u, key=None):
    s = w.sides[u]
    cand = w.get(f"/investigations/{s['job']}/candidates", u)["candidates"][0]["candidate"]
    link = w.get(f"/investigations/{s['job']}/events", u, window=cand["period"]["start"][:10],
                 limit=1)["events"][0]["link"]
    body = {"candidate_id": cand["candidate_id"], "reason": f"reason-{u}",
            "evidence": [{k: link[k] for k in ("source_id", "source_event_id", "raw_locator")}]}
    return lambda: w.call("POST", f"/investigations/{s['job']}/findings", u,
                          headers={"Idempotency-Key": key or f"f-{u}"}, json=body)


@pytest.fixture(scope="module")
def kept(world):
    """Both analysts keep a finding at the same time, each sending the same request twice at once."""
    w = world
    out = _parallel({(u, i): _keep(w, u) for u in SIDES for i in range(2)})
    for u in SIDES:
        ok = {r.json()["finding"]["finding_id"] for r in (out[(u, 0)], out[(u, 1)]) if r.status_code in (200, 201)}
        (w.sides[u]["fid"],) = ok
    return out


def test_concurrent_reviews_keep_one_finding_each(world, kept):
    w = world
    for u, subjects in SIDES.items():
        rs = [kept[(u, i)] for i in range(2)]
        # one finding; the replay answers it (21A-D3)
        assert sorted(r.status_code for r in rs) == [200, 201], [r.text[:200] for r in rs]
        f = w.get(f"/findings/{w.sides[u]['fid']}", u)["finding"]
        assert f["subject_ref"] in subjects and f["claims"][0]["text"] == f"reason-{u}"
    assert w.count("SELECT count(*) FROM findings") == 2
    # a sequential retry after the race answers 200 with the same finding
    for u in SIDES:
        r = _keep(w, u)()
        assert r.status_code == 200 and r.json()["finding"]["finding_id"] == w.sides[u]["fid"]


def test_no_cross_case_leakage(world, kept):
    w = world
    for u, other in (("user-a", "user-b"), ("user-b", "user-a")):
        mine, theirs = w.sides[u], w.sides[other]
        for path in (f"/cases/{theirs['case']}", f"/investigations/{theirs['job']}",
                     f"/investigations/{theirs['job']}/timeline", f"/investigations/{theirs['job']}/progress",
                     f"/findings/{theirs['fid']}", f"/selections/{theirs['selection']}"):
            assert w.call("GET", path, u).status_code == 404, (u, path)
        r = w.call("POST", f"/selections/{theirs['selection']}/launch", u, headers={"Idempotency-Key": "k-x"},
                   json={"scope_id": theirs["scope"], "source_ids": ["src-1"], "interval": {
                       "start": "2026-01-01T00:00:00Z", "end": "2026-01-09T00:00:00Z"}, "reason": "reason-x"})
        assert r.status_code == 404
        views = [w.get(f"/investigations/{mine['job']}/events", u, limit=200),
                 w.get(f"/investigations/{mine['job']}/subjects", u),
                 w.get(f"/investigations/{mine['job']}/candidates", u),
                 w.get(f"/investigations/{mine['job']}/deviations", u, limit=500),
                 w.get(f"/cases/{mine['case']}/report", u),
                 w.get("/sources/status", u)]
        text = json.dumps(views)
        assert not any(s in text for s in SIDES[other]), u
        assert theirs["case"] not in text and theirs["job"] not in text
        (status,) = views[-1]
        assert {i["job_id"] for i in status["investigations"]} <= {mine["job"]}
    assert w.count("SELECT count(*) FROM jobs") == 2  # the refused launch created nothing


# Races found by this suite (21A-D2, 21A-D3; fixed by argus.db.idempotency); forced with a barrier so the result is
# deterministic ----------------------------------------------------------------------------------------------------

@contextmanager
def _both_past(monkeypatch, module, name):
    """Make two concurrent requests both pass `module.name` before either continues (bounded wait), i.e. both
    finish their idempotency read before either writes."""
    barrier, real = threading.Barrier(2, timeout=5), getattr(module, name)

    def held(*args, **kw):
        out = real(*args, **kw)
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return out

    monkeypatch.setattr(module, name, held)
    yield


def test_zz_concurrent_identical_launches_answer_the_same_run(world, monkeypatch):
    w, u = world, "user-a"
    s = w.sides[u]
    sel = w.ok("POST", f"/cases/{s['case']}/selections", u, json={"method": "pasted",
                                                                 "text": " ".join(s["subjects"])})
    body = {"scope_id": s["scope"], "source_ids": ["src-1"], "interval": interval(), "reason": "reason-a"}
    with _both_past(monkeypatch, selections_api, "check_scope"):
        out = _parallel({i: (lambda: w.call("POST", f"/selections/{sel['selection_id']}/launch", u,
                                            headers={"Idempotency-Key": "k-race"}, json=body)) for i in range(2)})
    assert w.count("SELECT count(*) FROM jobs WHERE idempotency_key = 'k-race'") == 1  # never two runs
    assert sorted(r.status_code for r in out.values()) == [200, 201], [r.json().get("code") for r in out.values()]


def test_zz_concurrent_identical_keeps_answer_the_same_finding(world, kept, monkeypatch):
    w, u = world, "user-b"
    keep = _keep(w, u, key="f-race")
    with _both_past(monkeypatch, discovery_api, "_candidate"):
        out = _parallel({i: keep for i in range(2)})
    assert w.count("SELECT count(*) FROM findings") == 3  # never two findings for one key
    assert sorted(r.status_code for r in out.values()) == [200, 201], [r.json().get("code") for r in out.values()]
