"""12C API: approved exceptions (two people, expiry labelled), catalog provenance changes, agent tool activity, the
AI activity timeline with correlation and summary context, and the optional module: with ai_governance removed a
saved finding reopens with its text, AI-specific queries answer 424 and unrelated analyses still work.
Structural fixtures only: opaque tokens, a handful of inline rows in tmp exports."""

import json
from datetime import UTC, datetime, timedelta

import pytest
import test_api_aigov as aig
import test_discovery_api as base
from fastapi.testclient import TestClient

from argus.analytics.store import store
from argus.app import create_app
from argus.contracts import EventRef, Interval
from argus.correlation import store as correlation_store
from argus.correlation.model import (
    Anchor,
    Chain,
    Correlation,
    Counts,
    Link,
    Observation,
    Truncation,
)

API = "/api/v1"
J = "/ai-governance"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", aig.ROWS)
    e = base.make_env(tmp_path, aig.MODULES | {"correlation", "alerts", "reports"})
    aig.site_config(tmp_path)
    e.tmp = tmp_path
    return e


def url(e, tail=""):
    return f"{API}/investigations/{e.job}{J}{tail}"


def exc_body(**kw):
    return {"subject_id": "subj-a", "model_key": "cat:cat-b1", "reference": "exc-ref-1", "reason": "reason-x",
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": "2026-01-03T00:00:00Z", **kw}


# ---- exceptions -------------------------------------------------------------------------------------------------

def test_exception_needs_a_different_approver_and_is_labelled_expired(env):
    before = aig.run(env).json()
    r = env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-a"])
    assert r.status_code == 201, r.json()
    x = r.json()
    assert (x["state"], x["status"], x["requested_by"], x["overlaps_run"]) == ("requested", "requested", "user-a", True)
    eid = x["exception_id"]
    # the analyst cannot decide (no permission); the approver sees it pending
    assert env.c.post(f"{API}{J}/exceptions/{eid}/approve", json={}, headers=env.h["user-a"]).status_code == 403
    pending = env.c.get(f"{API}{J}/exceptions/pending", headers=env.h["approver-1"])
    assert [p["exception_id"] for p in pending.json()] == [eid]
    ok = env.c.post(f"{API}{J}/exceptions/{eid}/approve", json={"note": "n-1"}, headers=env.h["approver-1"])
    assert ok.status_code == 200, ok.json()
    assert (ok.json()["state"], ok.json()["decided_by"], ok.json()["status"]) == ("approved", "approver-1", "expired")
    again = env.c.post(f"{API}{J}/exceptions/{eid}/refuse", json={}, headers=env.h["approver-1"])
    assert again.status_code == 409 and again.json()["code"] == "already_decided"
    assert env.c.get(f"{API}{J}/exceptions/pending", headers=env.h["approver-1"]).json() == []
    # an open-ended one is in effect; neither touches the evidence
    y = env.c.post(url(env, "/exceptions"), json=exc_body(effective_to=None), headers=env.h["user-a"]).json()
    env.c.post(f"{API}{J}/exceptions/{y['exception_id']}/approve", json={}, headers=env.h["approver-1"])
    h = env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()
    assert [(e["status"], e["reference"]) for e in h["exceptions"]] == [("expired", "exc-ref-1"),
                                                                        ("in_effect", "exc-ref-1")]
    after = aig.get(env).json()
    assert after["summaries"] == before["summaries"] and after["stored"]["review"] == before["stored"]["review"]


def test_exception_request_validation_and_self_decision(env):
    aig.run(env)
    post = lambda **kw: env.c.post(url(env, "/exceptions"), json=exc_body(**kw), headers=env.h["user-a"])
    assert post(model_key="cat:nope").status_code == 404
    assert post(effective_to="2025-12-01T00:00:00Z").json()["code"] == "invalid_period"
    assert post(reference="  ").status_code == 422
    assert env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-b"]).status_code == 404
    eid = post().json()["exception_id"]
    with env.db.transaction() as conn:  # an approver recorded as the requester cannot decide it
        appr = conn.execute("SELECT id FROM users WHERE username = 'approver-1'").fetchone()[0]
        conn.execute("UPDATE aigov_exceptions SET requested_by = ? WHERE id = ?", (appr, eid))
    r = env.c.post(f"{API}{J}/exceptions/{eid}/approve", json={}, headers=env.h["approver-1"])
    assert r.status_code == 409 and r.json()["code"] == "self_decision"
    assert env.c.post(f"{API}{J}/exceptions/aie-x/approve", json={}, headers=env.h["approver-1"]).status_code == 404



def test_a_decision_racing_another_cannot_overwrite_it(env, monkeypatch):
    """Sentinel M1: the decision is a conditional update; a refusal committed after this approval's check wins."""
    from argus.api import aigov_history_routes as routes
    aig.run(env)
    eid = env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-a"]).json()["exception_id"]
    real, raced = routes._one, []

    def stale(conn, exception_id):
        row = real(conn, exception_id)
        if not raced:  # another approver refuses between this request's check and its update
            raced.append(1)
            with env.db.transaction() as other:
                other.execute("UPDATE aigov_exceptions SET state = 'refused', decided_at = '2026-01-01T00:00:00Z', "
                              "decided_by = (SELECT id FROM users WHERE username = 'admin-1') WHERE id = ?",
                              (exception_id,))
        return row

    monkeypatch.setattr(routes, "_one", stale)
    r = env.c.post(f"{API}{J}/exceptions/{eid}/approve", json={}, headers=env.h["approver-1"])
    assert r.status_code == 409 and r.json()["code"] == "already_decided"
    with env.db.transaction() as conn:
        assert conn.execute("SELECT state FROM aigov_exceptions WHERE id = ?", (eid,)).fetchone()[0] == "refused"

# ---- provenance changes -----------------------------------------------------------------------------------------

def test_provenance_changes_between_reviews_never_alter_states(env):
    first = aig.run(env).json()
    h = env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()
    assert h["provenance"]["state"] == "available" and h["provenance"]["changes"] == []
    assert h["provenance"]["catalog_ids"] == ["cat-b1", "cat-c1"]
    (env.tmp / "exports" / "catalog.csv").write_text(
        "cid,model,version,status,auth,repo\n"
        "cat-b1,model-b,v1,status-z,auth-cat,repo-2\n"
        "cat-c1,model-c,v1,status-b,auth-cat,repo-1\n")
    second = aig.run(env).json()
    h = env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()
    changes = [(c["catalog_id"], c["field"], c["before"], c["after"]) for c in h["provenance"]["changes"]]
    assert changes == [("cat-b1", "repository", "repo-1", "repo-2"), ("cat-b1", "approval_status", "status-a",
                                                                       "status-z")]
    assert [s["used_by_review"] for s in h["provenance"]["snapshots"]] == [False, True]
    assert aig.summary(second, "cat-b1")["summary"]["states"] == aig.summary(first, "cat-b1")["summary"]["states"]


def test_history_before_a_review_and_after_expiry(env):
    h = env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()
    assert h["state"] == "not_run" and h["provenance"]["state"] == "no_review"
    aig.run(env)
    env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-a"])
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    h = env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()
    assert h["state"] == "expired" and len(h["exceptions"]) == 1  # durable like findings


# ---- agent tool activity ----------------------------------------------------------------------------------------

def agent_config(tmp):
    path = tmp / "config" / "aigov.json"
    site = json.loads(path.read_text())
    site["config"]["observation"] = {
        "id": "obs", "version": "2", "approved": True, "approved_by": "reviewer-1",
        "sources": [{"source_id": "src-1", "category": "agent_session"}],
        "rules": [{"id": "r-agent", "source_id": "src-1", "category": "agent_session",
                   "resource_pattern": r"(?P<model>[a-z-]+)@(?P<version>v\d+)"}],
        "tool_rules": [{"id": "t-1", "source_id": "src-1", "tool_category": "cat-tool",
                        "resource_pattern": r"(?P<tool>other-.*)"}],
    }
    path.write_text(json.dumps(site))


def test_agent_activity(env):
    r = env.c.get(url(env, "/agent-activity"), headers=env.h["user-a"])
    assert r.status_code == 200 and r.json()["state"] == "not_run"
    agent_config(env.tmp)
    aig.run(env)
    body = env.c.get(url(env, "/agent-activity"), headers=env.h["user-a"]).json()
    assert body["state"] == "available", body
    act = body["activity"]
    assert act["sources"] == ["src-1"] and act["rows_in_scope"] == 3 and act["tool_rows"] == 1
    (item,) = act["items"]
    assert (item["subject_id"], item["tool_category"], item["tool"], item["record_count"]) == (
        "subj-a", "cat-tool", "other-row", 1)
    assert [a["categories"] for a in act["agents"]] == [[{"tool_category": "cat-tool", "record_count": 1}]]
    assert [x["source_id"] for x in body["reads"]] == ["src-1"]


def test_review_stored_before_12c_reports_not_computed(env):
    aig.run(env)
    with env.db.transaction() as conn:
        raw = json.loads(conn.execute("SELECT record_json FROM aigov_reviews").fetchone()[0])
        raw.pop("agent_activity"), raw.pop("catalog_digest")
        conn.execute("UPDATE aigov_reviews SET record_json = ?", (json.dumps(raw),))
    assert env.c.get(url(env, "/agent-activity"), headers=env.h["user-a"]).json()["state"] == "not_computed"
    assert env.c.get(url(env, "/history"), headers=env.h["user-a"]).json()["provenance"]["state"] == "not_recorded"


# ---- AI timeline ------------------------------------------------------------------------------------------------

def _correlation(ref: EventRef) -> Correlation:
    t = datetime(2026, 1, 4, 10, tzinfo=UTC)
    other = EventRef(source_id="src-1", source_event_id="eid-9")
    obs = (Observation(obs_id="o1", refs=(ref,), source_ids=("src-1",), lineages=("l1",), at=t,
                       precision_seconds=1, subject_id="subj-a"),
           Observation(obs_id="o2", refs=(other,), source_ids=("src-1",), lineages=("l1",), at=t + timedelta(hours=1),
                       precision_seconds=1, subject_id="subj-a"))
    link = Link(link_id="lk-1", earlier="o1", later="o2", order="preceded", strength="shared_resource", keys=(),
                delta_seconds=3600, precision_seconds=1, skew_seconds=0, window="within", independent=False,
                explanation="expl-1")
    iv = Interval(start=t, end=t + timedelta(hours=2))
    return Correlation(anchor=Anchor(kind="event", period=iv), window=iv, window_clipped=False,
                       counts=Counts(rows=2, duplicates_removed=0, copies_collapsed=0, observations=2, links=1,
                                     links_followed=1, chains=1, unlinked_skew_unset=0, unlinked_uncertain=0),
                       chains=(Chain(chain_id="ch-1", observations=obs, links=(link,), anchored=("o1",), span=iv,
                                     independent_lineages=1),),
                       truncation=Truncation(retrieval=False, fan_out=False, depth=False, co_occurrence=False))


def test_ai_timeline_orders_by_time_keeps_gaps_and_joins_stored_links(env):
    aig.run(env)
    with env.db.transaction() as conn:
        correlation_store.save(conn, env.job, "key-1", _correlation(EventRef(source_id="src-1",
                                                                            source_event_id="eid-0")))
    q = {"subject": "subj-a", "model": "cat:cat-b1"}
    r = env.c.get(url(env, "/ai-timeline"), params=q, headers=env.h["user-a"])
    assert r.status_code == 200, r.json()
    body = r.json()
    tl = body["timeline"]
    assert tl["order"] == ["present"] and tl["order_note"] == "one_stage"
    assert {g["stage"]: g["value"] for g in tl["gaps"]} == {"transferred": "unknown", "executed": "unknown",
                                                            "remotely_invoked": "unknown"}
    assert tl["entries"][0]["at"] == "2026-01-04T10:00:00Z" and tl["entries"][0]["record_count"] == 2
    assert body["correlation"]["state"] == "available"
    assert [c["link"]["link_id"] for c in body["correlation"]["links"]] == ["lk-1"]
    assert body["summaries"]["state"] == "available"
    assert env.c.get(url(env, "/ai-timeline"), params={**q, "model": "cat:nope"},
                     headers=env.h["user-a"]).status_code == 404
    assert env.c.get(url(env, "/ai-timeline"), params=q, headers=env.h["user-b"]).status_code == 404


def test_ai_timeline_without_correlation_module(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", aig.ROWS)
    e = base.make_env(tmp_path, aig.MODULES)
    aig.site_config(tmp_path)
    aig.run(e)
    body = e.c.get(f"{API}/investigations/{e.job}{J}/ai-timeline", params={"subject": "subj-a", "model": "cat:cat-b1"},
                   headers=e.h["user-a"]).json()
    assert body["correlation"]["state"] == "module_unavailable" and body["summaries"]["state"] == "module_unavailable"
    assert body["timeline"]["order"] == ["present"]


# ---- optional module: remove it and reopen a saved finding ------------------------------------------------------

def test_module_removed_finding_text_survives_ai_queries_424_and_other_analyses_work(env):
    aig.run(env)
    eid = env.c.post(url(env, "/exceptions"), json=exc_body(), headers=env.h["user-a"]).json()["exception_id"]
    env.c.post(f"{API}{J}/exceptions/{eid}/approve", json={}, headers=env.h["approver-1"])
    store(env.db, env.job, base.ANALYTICS, (base.dev(3, 4.0), base.dev(4, 3.5)))
    cid = base.candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    text = "AI governance: model cat-b1 present on subj-a; approved exception exc-ref-1 expired"
    saved = base.save(env, cid, reason=text, evidence=[{"source_id": "src-1", "source_event_id": "eid-0"}])
    assert saved.status_code == 201, saved.json()
    fid = saved.json()["finding"]["finding_id"]

    settings = env.app.state.settings.model_copy(
        update={"enabled_modules": frozenset({"file_export", "analytics", "discovery", "inference", "correlation",
                                              "alerts", "reports"})})
    app = create_app(settings)
    app.state.discovery_config = base.CONFIG
    c, h = TestClient(app), env.h["user-a"]
    # the saved finding reopens with its text, every version
    f = c.get(f"{API}/findings/{fid}", headers=h)
    assert f.status_code == 200 and f.json()["finding"]["disposition"]["reason"] == text
    assert c.get(f"{API}/findings/{fid}/versions", headers=h).json()[0]["finding"]["disposition"]["reason"] == text
    assert [x["finding"]["finding_id"] for x in c.get(f"{API}/cases/{env.case}/findings", headers=h).json()] == [fid]
    # AI-specific queries are unavailable
    job = f"{API}/investigations/{env.job}{J}"
    for r in (c.get(f"{job}/history", headers=h), c.get(f"{job}/agent-activity", headers=h),
              c.get(f"{job}/ai-timeline", params={"subject": "subj-a", "model": "cat:cat-b1"}, headers=h),
              c.post(f"{job}/exceptions", json=exc_body(), headers=h),
              c.get(f"{API}{J}/exceptions/pending", headers=env.h["approver-1"]),
              c.post(f"{API}{J}/exceptions/{eid}/refuse", json={}, headers=env.h["approver-1"]),
              c.get(job, headers=h), c.post(job, headers=h), c.get(f"{API}{J}/catalog", headers=h)):
        assert r.status_code == 424 and r.json()["code"] == "module_unavailable", r.json()
    # unrelated analyses still answer
    inv = f"{API}/investigations/{env.job}"
    for path in (f"{inv}/timeline", f"{inv}/deviations", f"{inv}/candidates", f"{API}/alerts",
                 f"{API}/cases/{env.case}/report", f"{inv}/summaries?subject=subj-a&level=daily"):
        r = c.get(path, headers=h)
        assert r.status_code == 200, (path, r.json())
    # the module's records were kept, not deleted: re-enabling shows them again
    with app.state.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM aigov_exceptions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM aigov_reviews").fetchone()[0] == 1
