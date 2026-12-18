"""12B API: AI governance review of a run (stored job-scoped, expiring with the checkpoints), the catalog inventory
and analyst explanations that never change evidence states. Structural fixtures only: opaque tokens, a handful of
inline rows in tmp exports."""

import json

import pytest
import test_discovery_api as base
from test_discovery_api import db_text

API = "/api/v1"
ROWS = [  # ts, subject, resource (the run's file source: artifacts seen on disk)
    ("2026-01-04T10:00:00+00:00", "subj-a", "model-b@v1"),
    ("2026-01-04T11:00:00+00:00", "subj-a", "model-b@v1"),
    ("2026-01-05T10:00:00+00:00", "subj-a", "other-row"),
    ("2026-01-04T10:00:00+00:00", "subj-b", "model-b@v1"),  # outside the approved subjects
]
MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "ai_governance"})
CSV = {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'}
BOUNDS = {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 300, "max_field_chars": 60,
          "max_fields": 10, "max_page_size": 50}
CATALOG_CSV = ("cid,model,version,status,auth,repo\n"
               "cat-b1,model-b,v1,status-a,auth-cat,repo-1\n"
               "cat-c1,model-c,v1,status-b,auth-cat,repo-1\n")
GRANTS_CSV = "who,kind,tk,target,from,auth\nsubj-a,subject,model,cat-c1,2026-01-01T00:00:00+00:00,auth-g\n"


def mapping(record, fields, dated=False):
    m = {"id": f"map-{record}", "version": "1", "approved": True, "approved_by": "reviewer-1", "record": record,
         "fields": fields}
    return m | ({"timestamp_formats": ["iso8601"], "timestamps_carry_offset": True} if dated else {})


def site_config(tmp_path, grants=True, approved=True):
    (tmp_path / "exports" / "catalog.csv").write_text(CATALOG_CSV)
    (tmp_path / "exports" / "grants.csv").write_text(GRANTS_CSV)
    cfg = {
        "catalog": {"path": str(tmp_path / "exports" / "catalog.csv"), "format": CSV, "bounds": BOUNDS,
                    "mapping": mapping("catalog", {"catalog_id": "cid", "model": "model", "version": "version",
                                                   "approval_status": "status", "authority": "auth",
                                                   "repository": "repo"})},
        "catalog_version": "cat-snap-1",
        "grants": {"path": str(tmp_path / "exports" / "grants.csv"), "format": CSV, "bounds": BOUNDS,
                   "mapping": mapping("grant", {"principal": "who", "principal_kind": "kind", "target_kind": "tk",
                                                "target": "target", "effective_from": "from", "authority": "auth"},
                                      dated=True)} if grants else None,
        "observation": {
            "id": "obs", "version": "1", "approved": True, "approved_by": "reviewer-1",
            "sources": [{"source_id": "src-1", "category": "file"},
                        {"source_id": "src-repo", "category": "repository", "repositories": ["repo-1"]},
                        {"source_id": "src-proc", "category": "process"}],
            "rules": [{"id": "r-file", "source_id": "src-1", "category": "file",
                       "resource_pattern": r"(?P<model>[a-z-]+)@(?P<version>v\d+)"}],
        },
        "max_events": 50, "source_timeout_seconds": 5, "max_refs": 10,
    }
    (tmp_path / "config" / "aigov.json").write_text(json.dumps(
        {"approved": approved, "approved_by": "reviewer-1", "version": "site-1", "config": cfg}))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", ROWS)
    e = base.make_env(tmp_path, MODULES)
    site_config(tmp_path)
    e.tmp = tmp_path
    return e


def run(e, user="user-a"):
    return e.c.post(f"{API}/investigations/{e.job}/ai-governance", headers=e.h[user])


def get(e, user="user-a"):
    return e.c.get(f"{API}/investigations/{e.job}/ai-governance", headers=e.h[user])


def summary(body, catalog_id):
    return next(s for s in body["summaries"] if s["summary"]["model"]["catalog_id"] == catalog_id)


def test_artifact_present_alone_is_neither_download_nor_execution(env):
    assert get(env).json()["state"] == "not_run"
    r = run(env)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["computed_by"] == "user-a"
    b = summary(body, "cat-b1")
    s = b["summary"]
    assert b["model_key"] == "cat:cat-b1" and s["subject_id"] == "subj-a" and s["identity_kinds"] == ["user"]
    assert s["states"]["present"] == "observed"
    # The file source alone says nothing about who downloaded the artifact or whether it ran.
    assert s["states"]["transferred"] == "unknown" and s["basis"]["transferred"] == "incomplete_coverage:src-repo"
    assert s["states"]["executed"] == "unknown" and s["basis"]["executed"] == "incomplete_coverage:src-proc"
    assert s["states"]["remotely_invoked"] == "unknown" and s["basis"]["remotely_invoked"] == "no_source_configured"
    assert s["states"]["authorized"] == "not_observed"  # grants loaded; none names cat-b1
    ev = [x for x in body["stored"]["review"]["evidence"] if x["model"]["catalog_id"] == "cat-b1"]
    assert [x["state"] for x in ev] == ["present"]
    assert ev[0]["match_strength"] == "weak" and ev[0]["record_count"] == 2  # subj-b's row is outside the scope
    assert {x["source_event_id"] for x in ev[0]["provenance"]["refs"]} == {"eid-0", "eid-1"}
    assert body["stored"]["reads"] == [{"source_id": "src-1", "state": "complete", "reason": None, "rows": 3,
                                        "withheld": 0}]
    refs = {x["record"]: x["state"] for x in body["stored"]["references"]}
    assert refs == {"catalog": "loaded", "grant": "loaded", "delegation": "not_configured"}
    assert get(env).json() == body


def test_coverage_decides_not_observed_and_grants_feed_access_history(env):
    body = run(env).json()
    c = summary(body, "cat-c1")["summary"]
    assert c["states"]["authorized"] == "observed"
    assert c["states"]["present"] == "not_observed" and c["basis"]["present"] == "covered:src-1"
    (grant,) = [x for x in body["stored"]["review"]["evidence"] if x["state"] == "authorized"]
    assert grant["provenance"]["grant"]["authority"] == "auth-g" and grant["effective"]["start"] == "2026-01-01T00:00:00Z"


def test_without_grants_authorized_stays_unknown(env):
    site_config(env.tmp, grants=False)
    s = summary(run(env).json(), "cat-b1")["summary"]
    assert s["states"]["authorized"] == "unknown" and s["basis"]["authorized"] == "grants_not_loaded"


def test_stored_without_record_text_and_expires_with_checkpoints(env):
    run(env)
    text = db_text(env)
    assert "other-row" not in text  # unclassified record text is never stored
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
        assert conn.execute("SELECT count(*) FROM aigov_reviews").fetchone()[0] == 0
    assert get(env).json()["state"] == "expired"
    assert run(env).json()["state"] == "expired"


def test_explanation_is_stored_beside_and_never_changes_states(env):
    before = run(env).json()
    url = f"{API}/investigations/{env.job}/ai-governance/explanations"
    body = {"subject_id": "subj-a", "model_key": "cat:cat-b1", "kind": "approved_local_development",
            "reference": "ticket-1", "note": "note-1"}
    r = env.c.post(url, json=body, headers=env.h["user-a"])
    assert r.status_code == 201, r.json()
    x = r.json()
    assert (x["kind"], x["reference"], x["note"], x["author"]) == ("approved_local_development", "ticket-1",
                                                                   "note-1", "user-a")
    after = get(env).json()
    assert after["summaries"] == before["summaries"] and after["stored"] == before["stored"]
    assert [e["explanation_id"] for e in after["explanations"]] == [x["explanation_id"]]
    # durable: survives the review's expiry
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    assert get(env).json()["explanations"][0]["reference"] == "ticket-1"
    bad = env.c.post(url, json={**body, "model_key": "cat:nope"}, headers=env.h["user-a"])
    assert bad.status_code == 404
    assert env.c.post(url, json={**body, "reference": "  "}, headers=env.h["user-a"]).status_code == 422
    assert env.c.post(url, json={**body, "kind": "threat"}, headers=env.h["user-a"]).status_code == 422


def test_explanation_needs_a_stored_summary(env):
    r = env.c.post(f"{API}/investigations/{env.job}/ai-governance/explanations", headers=env.h["user-a"],
                   json={"subject_id": "subj-a", "model_key": "cat:cat-b1", "kind": "other", "reference": "ref-1"})
    assert r.status_code == 404 and r.json()["detail"]["state"] == "not_run"


def test_catalog_inventory(env):
    r = env.c.get(f"{API}/ai-governance/catalog", headers=env.h["user-a"])
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["catalog_version"] == "cat-snap-1"
    assert [(e["catalog_id"], e["approval_status"]) for e in body["entries"]] == [("cat-b1", "status-a"),
                                                                                    ("cat-c1", "status-b")]
    assert env.c.get(f"{API}/ai-governance/catalog", headers=env.h["approver-1"]).status_code == 403


def test_config_unset(env):
    (env.tmp / "config" / "aigov.json").unlink()
    assert run(env).json()["state"] == "config_unset"
    assert get(env).json()["state"] == "config_unset"
    assert env.c.get(f"{API}/ai-governance/catalog", headers=env.h["user-a"]).json()["state"] == "config_unset"
    site_config(env.tmp, approved=False)
    assert run(env).json()["state"] == "config_unset"


def test_not_found_outside_the_case(env):
    assert run(env, user="user-b").status_code == 404
    assert get(env, user="user-b").status_code == 404
    r = env.c.post(f"{API}/investigations/{env.job}/ai-governance/explanations", headers=env.h["user-b"],
                   json={"subject_id": "subj-a", "model_key": "cat:cat-b1", "kind": "other", "reference": "ref-1"})
    assert r.status_code == 404


def test_module_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "ROWS", ROWS)
    e = base.make_env(tmp_path)
    site_config(tmp_path)
    assert run(e).status_code == 424
    assert e.c.get(f"{API}/ai-governance/catalog", headers=e.h["user-a"]).status_code == 424
