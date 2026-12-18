"""08A API: ranked candidates from a job's stored deviations, on-demand model review (scripted FunctionModel through
the 07B scoped session), analyst-selected findings with versions, evidence follow-through and expiry, case scope
and the publication guard. Structural fixtures only: opaque tokens, a handful of inline rows in a tmp export."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

import argus.discovery
from argus.analytics import AnalyticsConfig, Baseline, Deviation, Feature, Label
from argus.analytics.store import store
from argus.api import discovery_routes
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import Interval
from argus.db import SourceConfig, save_source, ts
from argus.discovery import DiscoveryConfig
from argus.inference.config import ModelProvider
from argus.inference.scoped import SessionLimits
from argus.inference.service import Inference, Limits, RouteModel
from argus.registry import ModuleRegistry
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
TOKEN = "res-zq"  # record content marker: must never be stored outside the source

ROWS = [  # ts, subject, resource
    ("2026-01-02T10:00:00+00:00", "subj-a", "res-1"),
    ("2026-01-04T09:00:00+00:00", "subj-a", f"{TOKEN}-1"),
    ("2026-01-04T10:00:00+00:00", "subj-a", f"{TOKEN}-2"),
    ("2026-01-04T11:00:00+00:00", "subj-b", "res-2"),
]
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
LIMITS = SessionLimits(model=Limits(requests=6, output_retries=1, tool_calls=6, total_tokens=None, timeout_seconds=5),
                       events_per_call=10, events_per_session=20, scope_violations=3, concurrent_sessions=2,
                       field_chars=100, source_timeout_seconds=5)
# Test values (P-007), not production policy.
CONFIG = DiscoveryConfig(min_robust_z=3.0, join_gap_days=0, max_candidates=10, review_top_k=1,
                         review_context_days=0, review=LIMITS)
ANALYTICS = AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days")


def at(day: int) -> datetime:
    return T0 + day * DAY


def dev(day: int, z: float | None, label=Label.scored, source="src-1", reason=None) -> Deviation:
    base = Baseline(method="median_mad_all_days", period=Interval(start=at(day - 7), end=at(day)),
                    comparable_days=(), support=4, median=1.0, mad=1.0)
    return Deviation(source_ids=(source,), subject_ref="subj-a", period=Interval(start=at(day), end=at(day + 1)),
                     feature=Feature.events, value=2.0, baseline=base, robust_z=z,
                     abs_change=1.0, label=label, reason=reason)


class Script:
    def __init__(self, *steps):
        self.steps, self.n = list(steps), 0

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        step = self.steps[min(self.n, len(self.steps) - 1)]
        self.n += 1
        return ModelResponse(parts=list(step))


class ScriptedInference(Inference):
    def __init__(self, script: Script):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments={"discovery.context": "m-1"}, allowed_data_classes=("event_fields",))
        super().__init__(Settings(), [provider])
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


def window_call(day: int) -> ToolCallPart:
    return ToolCallPart(tool_name="get_events", args={"source_id": "src-1", "start": at(day).isoformat(),
                                                      "end": at(day + 1).isoformat()})


def final(day: int, claims) -> ToolCallPart:
    return ToolCallPart(tool_name="final_result", args={
        "period_start": at(day).isoformat(), "period_end": at(day + 1).isoformat(), "claims": claims,
        "uncertainty": "unc-1", "alternative_explanations": ["alt-1"], "missing_evidence": ["miss-1"]})


def good() -> Script:
    return Script([window_call(3)], [final(3, [{"text": "claim-1", "kind": "observed", "citations": ["ev-1", "ev-2"]},
                                               {"text": "claim-2", "kind": "hypothesis", "citations": []}])])


def make_env(tmp_path: Path, modules=frozenset({"file_export", "analytics", "discovery", "inference"})):
    export = tmp_path / "exports" / "export.csv"
    export.parent.mkdir()
    export.write_text("ts,subj,res,act,eid\n" + "".join(f"{t},{u},{r},act-1,eid-{i}\n"
                                                       for i, (t, u, r) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", worker_in_process=False, enabled_modules=modules,
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    app.state.discovery_config = CONFIG
    e = type("Env", (), {})()
    e.calls = 0

    def inference(conn, settings):
        e.calls += 1
        return ScriptedInference(e.script)

    app.state.inference_factory = inference
    e.script = good()
    tokens = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(export), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e.c, e.app, e.db, e.h = c, app, app.state.db, tokens
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    interval = {"start": at(0).isoformat(), "end": at(10).isoformat()}
    r = c.post(f"{API}/cases/{e.case}/scopes", headers=tokens["user-a"], json={
        "subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": interval, "purpose": "purpose-a",
        "valid_until": (datetime.now(UTC) + DAY).isoformat()})
    scope = r.json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{scope}/approve", headers=tokens["approver-1"]).status_code == 200
    r = c.post(f"{API}/investigations/launch", headers={**tokens["user-a"], "Idempotency-Key": "key-1"}, json={
        "case_id": e.case, "scope_id": scope, "subject_id": "subj-a", "source_id": "src-1", "reason": "reason-a",
        "interval": interval})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    with e.db.transaction() as conn:  # one committed window, as the worker would leave it
        conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, meta_json) "
                     "VALUES (?, 'src-1', ?, ?, ?, '{}')", (e.job, ts(at(0)), ts(at(10)), ts(at(0))))
        conn.execute("UPDATE jobs SET windows_committed = 1 WHERE id = ?", (e.job,))
    return e


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    # Two candidates: day 3 (two deviating days on src-1... and day 4) ranks first; day 8 is isolated.
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    return e


def candidates(e, user="user-a"):
    return e.c.get(f"{API}/investigations/{e.job}/candidates", headers=e.h[user])


def reviewed(e, cid):
    return e.c.post(f"{API}/investigations/{e.job}/candidates/{cid}/review", headers=e.h["user-a"])


def save(e, cid, key="fkey-1", **kw):
    body = {"candidate_id": cid, "reason": "reason-1", **kw}
    return e.c.post(f"{API}/investigations/{e.job}/findings", json=body,
                    headers={**e.h["user-a"], "Idempotency-Key": key})


def db_text(e) -> str:
    with e.db.transaction() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return "\n".join(str(tuple(row)) for t in tables for row in conn.execute(f"SELECT * FROM {t}"))


# Candidates -----------------------------------------------------------------------------------------------

def test_candidates_are_ranked_with_separate_components_and_review_bounds(env):
    r = candidates(env)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["review"] == {"available": True, "reason": None, "top_k": 1}
    first, second = body["candidates"]
    assert (first["candidate"]["period"]["start"], first["candidate"]["period"]["end"]) == (
        "2026-01-04T00:00:00Z", "2026-01-06T00:00:00Z")
    assert first["candidate"]["persistence"]["deviating_days"] == 2 and first["candidate"]["rank"] == 1
    assert second["candidate"]["isolated"] and second["candidate"]["magnitude"]["robust_z"] == 9.0
    assert first["review"]["state"] == "not_requested" and second["review"]["state"] == "outside_review_bound"
    assert first["publishable"] is False and second["publication_block"] == "isolated_deviation"


def test_empty_candidate_list_is_a_valid_result(tmp_path):
    e = make_env(tmp_path)
    store(e.db, e.job, ANALYTICS, (dev(3, 1.0),))
    body = candidates(e).json()
    assert body["state"] == "available" and body["candidates"] == []


def test_analytics_and_config_states_are_reported_not_invented(tmp_path):
    e = make_env(tmp_path)
    assert candidates(e).json()["state"] == "not_run"
    e.app.state.discovery_config = None
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0),))
    assert candidates(e).json() == {"job_id": e.job, "state": "config_unset", "review": None, "candidates": []}


# Model review ---------------------------------------------------------------------------------------------

def test_review_produces_a_draft_with_verified_citations_inside_the_window(env):
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    r = reviewed(env, cid)
    assert r.status_code == 200, r.json()
    rv = r.json()
    assert rv["state"] == "complete" and rv["reason"] is None
    draft = rv["draft"]
    assert [c["claim"]["text"] for c in draft["claims"]] == ["claim-1", "claim-2"]
    assert {ref["raw_locator"] for ref in draft["event_refs"]} == {"row:2", "row:3"}
    assert draft["period"] == {"start": "2026-01-04T00:00:00Z", "end": "2026-01-05T00:00:00Z"}
    assert draft["model_provenance"]["prompt_version"] == "scoped.evidence/1+discovery.review/1"
    assert draft["alternative_explanations"] == ["alt-1"] and draft["missing_evidence"] == ["miss-1"]
    listed = candidates(env).json()["candidates"][0]["review"]
    assert listed["state"] == "complete" and listed["draft"] == draft
    assert reviewed(env, cid).json() == rv and env.calls == 1  # a stored review is returned, not re-run


def test_review_scope_is_narrowed_to_the_window(env):
    env.script = Script([window_call(1)], [final(3, [])])  # day 1 is inside the run but outside the window
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    draft = reviewed(env, cid).json()["draft"]
    assert draft["scope_violations"] == [{"tool": "get_events", "code": "interval_out_of_scope"}]
    assert draft["events_retrieved"] == 0 and draft["claims"] == []


def test_review_beyond_top_k_is_refused(env):
    cid = candidates(env).json()["candidates"][1]["candidate"]["candidate_id"]
    r = reviewed(env, cid)
    assert r.status_code == 409 and r.json()["code"] == "review_out_of_bound" and env.calls == 0
    assert reviewed(env, "cand-missing").status_code == 404


def test_inference_unavailable_shows_statistics_and_no_fabricated_text(tmp_path):
    e = make_env(tmp_path, modules=frozenset({"file_export", "analytics", "discovery"}))
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0),))
    body = candidates(e).json()
    assert body["state"] == "available"
    assert body["review"] == {"available": False, "reason": "module_unavailable", "top_k": 1}
    (cand,) = body["candidates"]
    assert cand["review"] == {"state": "unavailable", "reason": "module_unavailable", "draft": None,
                              "reviewed_at": None}
    assert cand["candidate"]["signals"][0]["robust_z"] == 4.0  # statistical reasons still shown
    cid = cand["candidate"]["candidate_id"]
    rv = reviewed(e, cid).json()
    assert rv["state"] == "unavailable" and rv["draft"] is None and e.calls == 0
    # The analyst can still keep a finding on the statistical basis with evidence chosen in the explorer.
    r = save(e, cid, evidence=[{"source_id": "src-1", "raw_locator": "row:2"}])
    assert r.status_code == 201, r.json()
    f = r.json()["finding"]
    assert f["model_provenance"] is None and f["contrary_evidence"] == []
    assert [c["kind"] for c in f["claims"]] == ["analyst_note"]
    assert f["uncertainty"].startswith("Statistical basis only")
    assert save(e, cid, key="fkey-2", claims=[0]).json()["code"] == "review_not_available"


def test_unconfigured_route_is_unavailable_not_failed(env):
    env.app.state.inference_factory = lambda conn, s: Inference(s, [])
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    rv = reviewed(env, cid).json()
    assert (rv["state"], rv["reason"], rv["draft"]) == ("unavailable", "route_not_configured", None)


# Findings -------------------------------------------------------------------------------------------------

def reviewed_candidate(e) -> str:
    cid = candidates(e).json()["candidates"][0]["candidate"]["candidate_id"]
    assert reviewed(e, cid).json()["state"] == "complete"
    return cid


def test_selected_finding_persists_references_and_metadata_only(env):
    cid = reviewed_candidate(env)
    r = save(env, cid, claims=[0], severity="low")
    assert r.status_code == 201, r.json()
    view = r.json()
    f = view["finding"]
    assert f["version"] == 1 and f["subject_ref"] == "subj-a" and f["run_id"]
    assert [c["text"] for c in f["claims"]] == ["claim-1"]
    assert {x["raw_locator"] for x in f["event_refs"]} == {"row:2", "row:3"}
    assert f["comparison"]["method"] == "median_mad_all_days" and f["uncertainty"] == "unc-1"
    assert [c["text"] for c in f["contrary_evidence"]] == ["alt-1"] and f["missing_evidence"] == ["miss-1"]
    assert f["model_provenance"]["model"] == "m-1"
    assert f["disposition"]["state"] == "pending" and f["disposition"]["reason"] == "reason-1"
    assert f["disposition"]["analyst"] == "user-a"
    assert (f["severity"], f["evidence_confidence"], f["novelty"]) == ("low", None, None)
    assert view["publishable"] is False and view["publication_block"] == "discovery_only"
    assert TOKEN not in db_text(env)  # the model read the rows; nothing of their content was stored
    got = env.c.get(f"{API}/findings/{f['finding_id']}", headers=env.h["user-a"]).json()
    assert got["finding"] == f and got["case_id"] == env.case and got["job_id"] == env.job
    listed = env.c.get(f"{API}/cases/{env.case}/findings", headers=env.h["user-a"]).json()
    assert [x["finding"]["finding_id"] for x in listed] == [f["finding_id"]]


def test_finding_needs_evidence_and_valid_choices(env):
    cid = reviewed_candidate(env)
    assert save(env, cid).json()["code"] == "evidence_required"
    assert save(env, cid, key="k2", claims=[1]).json()["code"] == "evidence_required"  # hypothesis cites nothing
    assert save(env, cid, key="k3", claims=[7]).json()["code"] == "claim_not_found"
    r = save(env, cid, key="k4", evidence=[{"source_id": "src-9", "raw_locator": "row:2"}])
    assert r.status_code == 422 and r.json()["code"] == "evidence_out_of_scope"
    assert save(env, "cand-missing", key="k5", claims=[0]).status_code == 404
    r = env.c.post(f"{API}/investigations/{env.job}/findings", json={"candidate_id": cid, "reason": "r"},
                   headers=env.h["user-a"])
    assert r.status_code == 400 and r.json()["code"] == "idempotency_key_required"


def test_finding_creation_is_idempotent(env):
    cid = reviewed_candidate(env)
    a = save(env, cid, claims=[0])
    b = save(env, cid, claims=[0])
    assert (a.status_code, b.status_code) == (201, 200) and a.json() == b.json()
    c = save(env, cid, claims=[0], severity="high")
    assert c.status_code == 409 and c.json()["code"] == "idempotency_conflict"


def test_finding_edits_create_versions(env):
    cid = reviewed_candidate(env)
    fid = save(env, cid, claims=[0, 1]).json()["finding"]["finding_id"]
    url = f"{API}/findings/{fid}"
    r = env.c.post(f"{url}/versions", headers=env.h["user-a"], json={
        "base_version": 1, "reason": "reason-2", "disposition": "benign_explained", "drop_claims": [1],
        "evidence_confidence": "medium"})
    assert r.status_code == 201, r.json()
    v2 = r.json()
    assert v2["finding"]["version"] == 2 and v2["latest_version"] == 2
    assert [c["text"] for c in v2["finding"]["claims"]] == ["claim-1"]
    assert v2["finding"]["disposition"]["state"] == "benign_explained"
    assert v2["finding"]["evidence_confidence"] == "medium" and v2["finding"]["severity"] is None
    v1 = env.c.get(url, params={"version": 1}, headers=env.h["user-a"]).json()
    assert v1["finding"]["version"] == 1 and len(v1["finding"]["claims"]) == 2 and v1["latest_version"] == 2
    assert env.c.get(url, headers=env.h["user-a"]).json()["finding"]["version"] == 2
    assert [v["finding"]["version"] for v in env.c.get(f"{url}/versions", headers=env.h["user-a"]).json()] == [1, 2]
    stale = env.c.post(f"{url}/versions", headers=env.h["user-a"], json={"base_version": 1, "reason": "r"})
    assert stale.status_code == 409 and stale.json()["code"] == "version_conflict"
    empty = env.c.post(f"{url}/versions", headers=env.h["user-a"],
                       json={"base_version": 2, "reason": "r", "drop_claims": [0]})
    assert empty.status_code == 422 and empty.json()["code"] == "evidence_required"


# Evidence follow-through ----------------------------------------------------------------------------------

def test_each_claim_resolves_to_its_source_then_shows_expired_with_the_reference(env):
    cid = reviewed_candidate(env)
    fid = save(env, cid, claims=[0]).json()["finding"]["finding_id"]
    trail = env.c.get(f"{API}/findings/{fid}/evidence", headers=env.h["user-a"]).json()
    assert trail["total"] == 2 and [i["claims"] for i in trail["items"]] == [[0], [0]]
    assert {i["status"] for i in trail["items"]} == {"found"}
    assert {i["event"]["resource"] for i in trail["items"]} == {f"{TOKEN}-1", f"{TOKEN}-2"}  # read live
    with env.db.transaction() as conn:  # the run's temporary data expires
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
        assert conn.execute("SELECT count(*) FROM discovery_reviews").fetchone()[0] == 0
    trail = env.c.get(f"{API}/findings/{fid}/evidence", headers=env.h["user-a"]).json()
    assert [(i["status"], i["reason"], i["event"]) for i in trail["items"]] == [
        ("expired", "run_data_expired", None)] * 2
    assert {i["ref"]["raw_locator"] for i in trail["items"]} == {"row:2", "row:3"}  # reference retained
    assert env.c.get(f"{API}/findings/{fid}", headers=env.h["user-a"]).status_code == 200  # finding kept
    assert candidates(env).json()["state"] == "expired"


# Scope and publication ------------------------------------------------------------------------------------

def test_out_of_case_access_is_404(env):
    cid = reviewed_candidate(env)
    fid = save(env, cid, claims=[0]).json()["finding"]["finding_id"]
    b = env.h["user-b"]
    for r in (candidates(env, "user-b"),
              env.c.post(f"{API}/investigations/{env.job}/candidates/{cid}/review", headers=b),
              env.c.post(f"{API}/investigations/{env.job}/findings", json={"candidate_id": cid, "reason": "r"},
                         headers={**b, "Idempotency-Key": "kb"}),
              env.c.get(f"{API}/findings/{fid}", headers=b), env.c.get(f"{API}/findings/{fid}/versions", headers=b),
              env.c.get(f"{API}/findings/{fid}/evidence", headers=b),
              env.c.post(f"{API}/findings/{fid}/versions", json={"base_version": 1, "reason": "r"}, headers=b),
              env.c.get(f"{API}/cases/{env.case}/findings", headers=b)):
        assert r.status_code == 404, r.request.url


def keep_selection(e, key="skey-1", user="user-a", **kw):
    body = {"subject_ref": "subj-a", "period": {"start": at(5).isoformat(), "end": at(6).isoformat()},
            "evidence": [{"source_id": "src-1", "raw_locator": "row:2"}], "reason": "reason-s", **kw}
    return e.c.post(f"{API}/investigations/{e.job}/findings/selection", json=body,
                    headers={**e.h[user], "Idempotency-Key": key})


def test_a_finding_can_be_kept_from_analyst_selected_evidence_without_a_ranked_window(tmp_path):
    """21B: a day without a ranked window can be kept; no statistic is invented and it can never publish."""
    e = make_env(tmp_path)  # no analytics stored: no candidates at all
    r = keep_selection(e, severity="medium")
    assert r.status_code == 201, r.json()
    view = r.json()
    f = view["finding"]
    assert view["basis"] == {"kind": "analyst_selection", "job_id": e.job, "subject_ref": "subj-a",
                             "period": f["period"], "source_ids": ["src-1"]}
    assert view["candidate_id"] == "analyst_selection"
    assert [(c["kind"], c["text"]) for c in f["claims"]] == [("analyst_note", "reason-s")]
    assert f["comparison"] is None and f["model_provenance"] is None and f["severity"] == "medium"
    assert "no ranked window" in f["uncertainty"]
    assert view["publishable"] is False and view["publication_block"] == "analyst_selection"
    assert keep_selection(e, severity="medium").json() == view  # idempotent
    assert keep_selection(e, reason="other").status_code == 409
    # versions, challenge and evidence work on it like any finding
    fid = f["finding_id"]
    assert e.c.get(f"{API}/findings/{fid}/evidence", headers=e.h["user-a"]).status_code == 200
    edit = e.c.post(f"{API}/findings/{fid}/versions", headers=e.h["user-a"],
                    json={"base_version": 1, "reason": "reason-e", "disposition": "confirmed"})
    assert edit.status_code == 201 and edit.json()["basis"]["kind"] == "analyst_selection"


def test_a_selection_finding_stays_inside_the_run(tmp_path):
    e = make_env(tmp_path)
    assert keep_selection(e, subject_ref="subj-z").json()["code"] == "subject_out_of_scope"
    late = {"start": at(9).isoformat(), "end": at(12).isoformat()}
    assert keep_selection(e, key="k2", period=late).json()["code"] == "period_out_of_scope"
    r = keep_selection(e, key="k3", evidence=[{"source_id": "src-9", "raw_locator": "row:2"}])
    assert (r.status_code, r.json()["code"]) == (422, "evidence_out_of_scope")
    assert keep_selection(e, key="k4", evidence=[]).status_code == 422
    assert keep_selection(e, key="k5", user="user-b").status_code == 404


def test_discovery_has_no_publication_or_alert_path():
    paths = [route.path for route in discovery_routes.router.routes]
    assert paths and not [p for p in paths if "alert" in p or "publish" in p or "notif" in p]
    src = Path(argus.discovery.__file__).parent
    assert not [p for p in src.glob("*.py") if "argus.alerts" in p.read_text() or "import alerts" in p.read_text()]


def test_discovery_is_available_without_inference():
    reg = ModuleRegistry.resolve(settings=Settings(enabled_modules=frozenset({"analytics", "discovery"})))
    assert reg.status("discovery").status.value == "available"
    assert reg.status("inference").status.value == "disabled"


def test_gap_days_are_flagged_in_the_api(tmp_path):
    e = make_env(tmp_path)
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, None, Label.excluded_gap, reason="truncated"), dev(5, 4.0)))
    e.app.state.discovery_config = CONFIG.model_copy(update={"join_gap_days": 1})
    (cand,) = candidates(e).json()["candidates"]
    assert cand["candidate"]["coverage"] == {"state": "gaps", "gap_days": [
        {"source_id": "src-1", "day": date(2026, 1, 5).isoformat(), "reason": "truncated"}]}
