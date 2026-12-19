"""08C API: independent challenge (scripted FunctionModel on its own route through a fresh 07B scoped session),
deterministic verification without a model, analyst decisions, rejection and bounded deeper context. Structural
fixtures only: opaque tokens and a handful of inline rows (shared with test_discovery_api)."""

import json

import httpx
import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from test_discovery_api import (
    ANALYTICS,
    API,
    CONFIG,
    TOKEN,
    at,
    candidates,
    dev,
    final,
    make_env,
    reviewed,
    save,
)

from argus.analytics.store import store
from argus.db import ts
from argus.discovery.candidates import ChallengeConfig, ConsequentialPolicy
from argus.inference.config import ModelProvider
from argus.inference.scoped import CHALLENGE_INSTRUCTIONS
from argus.inference.service import Inference, RouteModel
from argus.settings import Settings

CHALLENGE = ChallengeConfig(session=CONFIG.review, context_days=0, deepen_max_days=2, deepen_max_requests=1,
                            consequential=ConsequentialPolicy(alert_referenced=True, min_severity="high",
                                                              min_evidence_confidence=None))


class Recorder:
    def __init__(self, *steps):
        self.steps, self.n, self.requests, self.instructions = list(steps), 0, [], []

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        self.requests.append(list(messages))
        self.instructions.append(info.instructions)
        step = self.steps[min(self.n, len(self.steps) - 1)]
        self.n += 1
        return ModelResponse(parts=list(step))


class TwoRoutes(Inference):
    """Drafting and challenge on different approved routes (providers and models)."""

    def __init__(self, scripts: dict[str, Recorder]):
        providers = [ModelProvider(id=f"prov-{n}", kind="openai_compatible", base_url=f"http://llm-{n}.internal",
                                   assignments={task: f"m-{n}"},
                                   allowed_data_classes=("event_fields", "free_text_content"))
                     for n, task in ((1, "discovery.context"), (2, "discovery.challenge"))]
        super().__init__(Settings(), providers)
        self.scripts = scripts

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.scripts[route.task], model_name=route.model_name),
                          httpx.AsyncClient())


def verdicts(*vs, conflicts=(), alternatives=("alt-c",)) -> ToolCallPart:
    return ToolCallPart(tool_name="final_result", args={
        "verdicts": [{"claim": n, "verdict": v, "citations": c, "note": "note-1"} for n, v, c in vs],
        "conflicting_evidence": [{"text": t, "citations": c} for t, c in conflicts],
        "alternative_explanations": list(alternatives), "uncertainty": "unc-c"})


def read(*ids) -> list[ToolCallPart]:
    return [ToolCallPart(tool_name="get_event", args={"event_id": i}) for i in ids]


def drafting(count=None) -> Recorder:
    claim = {"text": "claim-1", "kind": "observed", "citations": ["ev-1", "ev-2"]}
    if count is not None:
        claim["count"] = count
    return Recorder([ToolCallPart(tool_name="get_events", args={
        "source_id": "src-1", "start": at(3).isoformat(), "end": at(4).isoformat()})],
        [final(3, [claim, {"text": "claim-2", "kind": "hypothesis", "citations": []}])])


def setup(tmp_path, modules=frozenset({"file_export", "analytics", "discovery", "inference"}), count=None,
          challenge=CHALLENGE):
    e = make_env(tmp_path, modules=modules)
    e.app.state.discovery_config = CONFIG.model_copy(update={"challenge": challenge})
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5)))
    e.scripts = {"discovery.context": drafting(count), "discovery.challenge": Recorder([verdicts()])}
    e.app.state.inference_factory = lambda conn, s: TwoRoutes(e.scripts)
    return e


def keep(e, claims=(0, 1), **kw) -> str:
    cid = candidates(e).json()["candidates"][0]["candidate"]["candidate_id"]
    if claims:
        assert reviewed(e, cid).json()["state"] == "complete"
    r = save(e, cid, claims=list(claims), **kw)
    assert r.status_code == 201, r.json()
    return r.json()["finding"]["finding_id"]


def post(e, fid, path, body, user="user-a"):
    return e.c.post(f"{API}/findings/{fid}/{path}", json=body, headers=e.h[user])


def offline(e):
    e.app.state.inference_factory = lambda conn, s: Inference(s, [])  # no route: the model cannot run


@pytest.fixture
def env(tmp_path):
    return setup(tmp_path)


# Independence -----------------------------------------------------------------------------------------------

def test_challenge_runs_in_a_new_session_on_its_own_route_without_the_first_transcript(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder(read("ev-1"), [verdicts((1, "supported", ["ev-1"]))])
    r = post(env, fid, "challenge", {"base_version": 1})
    assert r.status_code == 200, r.json()
    rec = r.json()["record"]
    assert rec["model"]["state"] == "complete"
    draft = rec["model"]["draft"]
    assert draft["model_provenance"]["model"] == "m-2" and draft["model_provenance"]["provider"] == "prov-2"
    assert draft["model_provenance"]["prompt_version"].startswith("scoped.challenge/1")
    rec_c = env.scripts["discovery.challenge"]
    first = rec_c.requests[0]
    assert len(first) == 1 and isinstance(first[0], ModelRequest)  # no history carried over
    assert not [p for p in first[0].parts if isinstance(p, ToolReturnPart)]
    text = json.dumps([str(p) for p in first[0].parts])
    assert "claim-1" in text and "ev-1" in text  # claims and their re-retrieved citations
    assert TOKEN not in text and "Statistical reasons" not in text  # nothing of the drafting session
    assert rec_c.instructions[0] == CHALLENGE_INSTRUCTIONS
    assert env.scripts["discovery.context"].instructions[0] != CHALLENGE_INSTRUCTIONS
    # The citation was read live by the challenger through get_event, inside its own session.
    returned = [p for m in rec_c.requests[1] for p in getattr(m, "parts", ()) if isinstance(p, ToolReturnPart)]
    assert returned and returned[0].content["status"] == "found"
    f = r.json()["finding"]["finding"]
    assert f["version"] == 2 and f["claims"][0]["verification"] == "supported"


# Apply ------------------------------------------------------------------------------------------------------

def test_contradicted_claim_is_removed_and_conflicting_evidence_displayed(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder(read("ev-1", "ev-2"), [verdicts(
        (1, "contradicted", ["ev-2"]), conflicts=[("conflict-1", ["ev-2"])])])
    r = post(env, fid, "challenge", {"base_version": 1, "reason": "reason-c"})
    body = r.json()
    view = body["finding"]
    assert view["finding"]["version"] == 2 and view["latest_version"] == 2
    assert [c["text"] for c in view["finding"]["claims"]] == ["claim-2"]
    (removed,) = view["removed_claims"]
    assert removed["claim"]["text"] == "claim-1" and removed["by"] == "challenge"
    assert removed["reason"] == "challenge_contradicted" and removed["record_id"] == body["record"]["record_id"]
    contrary = {c["text"]: c for c in view["finding"]["contrary_evidence"]}
    assert contrary["conflict-1"]["kind"] == "observed" and contrary["conflict-1"]["event_refs"][0]["raw_locator"]
    assert "alt-c" in contrary
    assert [o["action"] for o in body["record"]["outcomes"]] == ["removed", "labeled_unresolved"]
    v1 = env.c.get(f"{API}/findings/{fid}", params={"version": 1}, headers=env.h["user-a"]).json()
    assert len(v1["finding"]["claims"]) == 2  # the earlier version stays readable
    assert TOKEN not in json.dumps(body)


def test_unsupported_factual_claim_is_labeled_unresolved(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder([verdicts((1, "unsupported", []), (2, "unsupported", []))])
    f = post(env, fid, "challenge", {"base_version": 1}).json()["finding"]["finding"]
    observed, hypothesis = f["claims"]
    assert (observed["verification"], observed["verification_reason"]) == ("unresolved", "challenge_unsupported")
    assert hypothesis["verification"] == "unchecked"  # a hypothesis never claimed to be observed


def test_missing_verdict_is_never_kept_as_verified(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder([verdicts()])
    f = post(env, fid, "challenge", {"base_version": 1}).json()["finding"]["finding"]
    assert [(c["verification"], c["verification_reason"]) for c in f["claims"]] == [("unresolved", "no_verdict")] * 2


# Deterministic verification ---------------------------------------------------------------------------------

def test_count_mismatch_is_detected_without_a_model(tmp_path):
    count = {"source_id": "src-1", "start": at(3).isoformat(), "end": at(4).isoformat(), "events": 2}
    e = setup(tmp_path, count=count)
    fid = keep(e)  # at review time the count was unknown (no window tiles the day)
    with e.db.transaction() as conn:  # committed windows that tile the counted day measure 3 events
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (e.job,))
        for lo, hi, n in ((0, 3, 1), (3, 4, 3), (4, 10, 1)):
            conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, "
                         "meta_json) VALUES (?, 'src-1', ?, ?, ?, ?)",
                         (e.job, ts(at(lo)), ts(at(hi)), ts(at(0)), json.dumps({"events": n})))
    offline(e)
    body = post(e, fid, "challenge", {"base_version": 1}).json()
    rec = body["record"]
    assert rec["model"] == {"state": "unavailable", "reason": "route_not_configured", "draft": None}
    first = rec["outcomes"][0]
    assert first["deterministic"]["reasons"] == ["count_mismatch"] and first["final"] == "contradicted"
    assert [c["text"] for c in body["finding"]["finding"]["claims"]] == ["claim-2"]
    assert body["finding"]["removed_claims"][0]["reason"] == "count_mismatch"


def test_citations_unresolved_after_expiry_are_labeled(env):
    fid = keep(env)
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    offline(env)
    body = post(env, fid, "challenge", {"base_version": 1}).json()
    assert {(r["state"], r["reason"]) for r in body["record"]["refs"]} == {("unresolved", "run_data_expired")}
    claim = body["finding"]["finding"]["claims"][0]
    assert (claim["verification"], claim["verification_reason"]) == ("unresolved", "citation_unresolved")
    assert claim["event_refs"]  # the reference is kept


def test_inference_module_off_still_verifies_deterministically(tmp_path):
    e = setup(tmp_path, modules=frozenset({"file_export", "analytics", "discovery"}))
    fid = keep(e, claims=(), evidence=[{"source_id": "src-1", "raw_locator": "row:2"}])
    view = e.c.get(f"{API}/findings/{fid}/challenges", headers=e.h["user-a"]).json()
    assert view["model"] == {"available": False, "reason": "module_unavailable"} and view["records"] == []
    body = post(e, fid, "challenge", {"base_version": 1}).json()
    rec = body["record"]
    assert rec["model"]["state"] == "unavailable" and rec["model"]["draft"] is None
    assert rec["refs"][0]["state"] == "live" and rec["outcomes"][0]["final"] == "passed"
    assert rec["result_version"] is None and body["finding"]["finding"]["version"] == 1  # nothing changed


def test_view_reports_a_missing_challenge_route_before_any_challenge(env):
    """Browser e2e finding: with inference on but no provider assigned to discovery.challenge, the finding page
    announced an independent model session; the view now reports the route as unavailable up front."""
    fid = keep(env)
    view = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()
    assert view["model"] == {"available": True, "reason": None}  # both routes configured
    offline(env)
    view = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()
    assert view["model"] == {"available": False, "reason": "route_not_configured"}


# Analyst decisions ------------------------------------------------------------------------------------------

def test_analyst_override_is_recorded_and_kept_by_later_challenges(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder([verdicts((1, "unsupported", []))])
    assert post(env, fid, "challenge", {"base_version": 1}).json()["finding"]["finding"]["version"] == 2
    r = post(env, fid, "claims/0/decision", {"base_version": 2, "decision": "accept", "reason": "override-1"})
    assert r.status_code == 201, r.json()
    claim = r.json()["finding"]["finding"]["claims"][0]
    assert (claim["verification"], claim["verification_reason"]) == ("analyst_accepted", "override-1")
    assert r.json()["record"]["decision"]["decision"] == "accept" and r.json()["record"]["analyst"] == "user-a"
    again = post(env, fid, "challenge", {"base_version": 3}).json()
    assert again["record"]["outcomes"][0]["action"] == "override_kept"
    assert again["finding"]["finding"]["claims"][0]["verification"] == "analyst_accepted"
    log = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()
    assert [x["kind"] for x in log["records"]] == ["challenge", "decision", "challenge"]
    assert "analyst_marked" in log["consequential"]


def test_remove_restore_and_correct_claims(env):
    fid = keep(env)
    r = post(env, fid, "claims/0/decision", {"base_version": 1, "decision": "remove", "reason": "why-1"})
    view = r.json()["finding"]
    assert [c["text"] for c in view["finding"]["claims"]] == ["claim-2"]
    assert view["removed_claims"][0]["by"] == "analyst" and view["removed_claims"][0]["reason"] == "why-1"
    r = post(env, fid, "claims/0/decision", {"base_version": 2, "decision": "accept", "reason": "why-2",
                                             "target": "removed"})
    view = r.json()["finding"]
    assert [c["text"] for c in view["finding"]["claims"]] == ["claim-2", "claim-1"] and view["removed_claims"] == []
    period = {"start": at(3).isoformat(), "end": at(4).isoformat()}
    r = post(env, fid, "claims/1/decision", {"base_version": 3, "decision": "correct", "reason": "why-3",
                                             "text": "claim-1b", "period": period})
    f = r.json()["finding"]["finding"]
    assert f["claims"][1]["text"] == "claim-1b" and f["claims"][1]["verification"] == "unchecked"
    assert f["period"] == {"start": "2026-01-04T00:00:00Z", "end": "2026-01-05T00:00:00Z"}
    bad = post(env, fid, "claims/1/decision", {"base_version": 4, "decision": "correct", "reason": "r",
                                               "period": {"start": at(-5).isoformat(), "end": at(1).isoformat()}})
    assert bad.status_code == 422 and bad.json()["code"] == "period_out_of_run"
    assert post(env, fid, "claims/9/decision", {"base_version": 4, "decision": "accept",
                                                "reason": "r"}).status_code == 404
    stale = post(env, fid, "claims/0/decision", {"base_version": 1, "decision": "accept", "reason": "r"})
    assert stale.status_code == 409 and stale.json()["code"] == "version_conflict"


def test_reject_with_reason_creates_a_version(env):
    fid = keep(env)
    r = post(env, fid, "reject", {"base_version": 1, "reason": "not-1"})
    assert r.status_code == 201, r.json()
    d = r.json()["finding"]["finding"]["disposition"]
    assert (d["state"], d["reason"], d["analyst"]) == ("rejected", "not-1", "user-a")
    assert r.json()["record"]["kind"] == "reject"
    assert post(env, fid, "reject", {"base_version": 1, "reason": "x"}).status_code == 409
    assert post(env, fid, "reject", {"base_version": 2, "reason": ""}).status_code == 422


# Deeper context ---------------------------------------------------------------------------------------------

def test_deepen_is_bounded_and_stays_inside_the_run(env):
    fid = keep(env)
    probe = ToolCallPart(tool_name="get_events", args={"source_id": "src-1", "start": at(1).isoformat(),
                                                       "end": at(2).isoformat()})
    env.scripts["discovery.challenge"] = Recorder([probe], [verdicts()])
    plain = post(env, fid, "challenge", {"base_version": 1}).json()["record"]
    assert plain["model"]["draft"]["scope_violations"] == [{"tool": "get_events", "code": "interval_out_of_scope"}]
    too_far = post(env, fid, "deepen", {"base_version": 2, "before": 3, "after": 0, "reason": "r"})
    assert too_far.status_code == 422 and too_far.json()["code"] == "deepen_out_of_bound"
    r = post(env, fid, "deepen", {"base_version": 2, "before": 2, "after": 1, "reason": "deeper-1"})
    assert r.status_code == 200, r.json()
    rec = r.json()["record"]
    assert rec["kind"] == "deepen" and rec["requested"] == [2, 1] and rec["clipped"] is False
    assert rec["interval"] == {"start": "2026-01-02T00:00:00Z", "end": "2026-01-07T00:00:00Z"}
    assert rec["model"]["draft"]["scope_violations"] == []  # the wider window is inside the challenger's scope
    assert rec["context"] == [{"source_id": "src-1", "interval": {"start": "2026-01-01T00:00:00Z",
                                                                  "end": "2026-01-11T00:00:00Z"},
                               "events": None, "complete": True}]
    latest = rec["result_version"] or 2
    again = post(env, fid, "deepen", {"base_version": latest, "before": 1, "after": 1, "reason": "r"})
    assert again.status_code == 409 and again.json()["code"] == "deepen_limit_reached"
    view = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()
    assert view["deepen"] == {"max_days": 2, "remaining": 0}


def test_deepen_is_cut_at_the_run_interval(tmp_path):
    e = setup(tmp_path, challenge=CHALLENGE.model_copy(update={"deepen_max_days": 30, "deepen_max_requests": 2}))
    fid = keep(e)
    rec = post(e, fid, "deepen", {"base_version": 1, "before": 30, "after": 30, "reason": "r"}).json()["record"]
    assert rec["clipped"] is True
    assert rec["interval"] == {"start": "2026-01-01T00:00:00Z", "end": "2026-01-11T00:00:00Z"}  # the run interval


def test_config_unset_reports_and_still_verifies(tmp_path):
    e = setup(tmp_path, challenge=None)
    fid = keep(e)
    rec = post(e, fid, "challenge", {"base_version": 1}).json()["record"]
    assert rec["model"]["state"] == "not_configured" and rec["model"]["reason"] == "config_unset"
    assert rec["refs"] and all(r["state"] == "live" for r in rec["refs"])
    assert post(e, fid, "deepen", {"base_version": 1, "before": 1, "after": 1,
                                   "reason": "r"}).json()["code"] == "config_unset"


# Consequential, scope, no minimum ---------------------------------------------------------------------------

def test_consequential_reasons_follow_site_policy(env):
    fid = keep(env, severity="high")
    assert env.c.get(f"{API}/findings/{fid}/challenges",
                     headers=env.h["user-a"]).json()["consequential"] == ["severity"]
    with env.db.transaction() as conn:
        conn.execute("INSERT INTO alerts (id, case_id, job_id, finding_id, finding_version, author, reason, "
                     "period_start, period_end, evidence_json, mode, status, created_at, updated_at) VALUES "
                     "('alrt-1', ?, ?, ?, 1, (SELECT id FROM users WHERE username = 'user-a'), 'r', ?, ?, '[]', "
                     "'test', 'draft', ?, ?)", (env.case, env.job, fid, ts(at(3)), ts(at(4)), ts(at(0)), ts(at(0))))
    reasons = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()["consequential"]
    assert reasons == ["alert_referenced", "severity"]


def test_out_of_case_access_is_404(env):
    fid = keep(env)
    for path, body in (("challenge", {"base_version": 1}), ("reject", {"base_version": 1, "reason": "r"}),
                       ("deepen", {"base_version": 1, "before": 0, "after": 0, "reason": "r"}),
                       ("claims/0/decision", {"base_version": 1, "decision": "accept", "reason": "r"})):
        assert post(env, fid, path, body, user="user-b").status_code == 404, path
    assert env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-b"]).status_code == 404


def test_challenge_never_pads_claims_or_findings(env):
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder([verdicts((1, "contradicted", ["ev-1"]),
                                                            (2, "contradicted", ["ev-1"]), alternatives=())])
    env.scripts["discovery.challenge"].steps.insert(0, read("ev-1"))
    view = post(env, fid, "challenge", {"base_version": 1}).json()["finding"]
    assert view["finding"]["claims"] == [] and len(view["removed_claims"]) == 2  # zero active claims is valid
    assert view["finding"]["event_refs"]  # references retained for the evidence trail
    listed = env.c.get(f"{API}/cases/{env.case}/findings", headers=env.h["user-a"]).json()
    assert len(listed) == 1


def test_concurrent_deepen_requests_cannot_exceed_the_limit(env, monkeypatch):
    """Sentinel L7: the deepen slot is reserved atomically before the (long) model call, so a second request racing
    the first finds the limit reached instead of also running."""
    import threading
    import time

    from argus.api import challenge_routes
    fid = keep(env)
    env.scripts["discovery.challenge"] = Recorder([verdicts()])
    real, calling, go, out = challenge_routes._model, threading.Event(), threading.Event(), {}

    def paused(*a, **k):
        if not calling.is_set():
            calling.set()
            assert go.wait(10)
            time.sleep(0.2)
        return real(*a, **k)

    monkeypatch.setattr(challenge_routes, "_model", paused)
    body = {"base_version": 1, "before": 1, "after": 1, "reason": "r"}

    def a():
        out["a"] = post(env, fid, "deepen", body)

    def b():
        assert calling.wait(10)
        out["b"] = post(env, fid, "deepen", body)
        go.set()

    threads = [threading.Thread(target=a), threading.Thread(target=b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert out["a"].status_code == 200, out["a"].json()
    assert (out["b"].status_code, out["b"].json()["code"]) == (409, "deepen_limit_reached")
    view = env.c.get(f"{API}/findings/{fid}/challenges", headers=env.h["user-a"]).json()
    assert view["deepen"]["remaining"] == 0 and [r["kind"] for r in view["records"]].count("deepen") == 1
