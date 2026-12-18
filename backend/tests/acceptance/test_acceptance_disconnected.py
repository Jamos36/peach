"""21A acceptance: disconnected providers.

1. Model provider down: an approved route whose endpoint refuses connections. Timeline, analytics, discovery,
   summaries, reconciliation and reports keep working; every model feature reports `unavailable` with the transport
   code (never a fabricated answer); the run outcome is unchanged by the failed background review.
2. Source disconnected mid-run: the days after the disconnect are gaps (never zero), the run ends partial with the
   reason, the source shows `disconnected` with its last success; after reconnecting, a resume reads only the
   missing days and the counts equal the export's.

Structural fixtures only (see _acceptance_world)."""

import pytest
from _acceptance_world import DAYS, SUBJECTS, at, build, expected, refused_port

pytestmark = pytest.mark.acceptance

A = SUBJECTS[:2]
TRANSPORT = {"connection_failed"}


@pytest.fixture(scope="module")
def model_down(tmp_path_factory):
    port = refused_port()
    w = build(tmp_path_factory.mktemp("model-down"), model_port=port, background_review=True)
    w.configure_unreachable_model(port)
    w.case_id = w.case("user-a")
    w.scope_id = w.scope("user-a", w.case_id)
    w.job_id, _ = w.launch("user-a", w.case_id, w.scope_id, budgets={"max_tokens": 5000, "max_model_requests": 8})
    w.row = w.run(w.job_id)
    return w


def test_run_completes_and_records_the_failed_background_review(model_down):
    w = model_down
    assert (w.row["state"], w.row["error_code"]) == ("complete", None)
    cands = w.get(f"/investigations/{w.job_id}/candidates", "user-a")
    assert cands["state"] == "available" and cands["candidates"]
    top = cands["candidates"][0]
    assert (top["candidate"]["subject_ref"], top["candidate"]["period"]["start"][:10]) == ("subj-a", "2026-01-06")
    assert (top["review"]["state"], top["review"]["reason"], top["review"]["draft"]) == (
        "unavailable", "connection_failed", None)
    usage = w.ok("GET", f"/investigations/{w.job_id}/usage", "user-a")
    # the failed call is on the ledger with zero measured tokens: no invented usage
    assert usage["totals"]["input_tokens"] == usage["totals"]["output_tokens"] == 0
    assert [r["task"] for r in usage["routes"]] == ["discovery.context"]


def test_non_model_features_work_while_the_model_is_down(model_down):
    w, job = model_down, model_down.job_id
    tl = w.get(f"/investigations/{job}/timeline", "user-a")
    assert tl["state"] == "available"
    assert [d["events"] for d in tl["days"]] == [expected(A, d) for d in range(DAYS)]
    dev = w.get(f"/investigations/{job}/deviations", "user-a")
    assert dev["state"] == "available" and dev["run"]["status"] == "stored" and dev["total"] > 0
    summaries = w.get(f"/investigations/{job}/summaries", "user-a", level="daily", subject="subj-a")
    assert summaries["state"] == "available"
    assert [s["events"] for s in summaries["summaries"]] == [expected(("subj-a",), d) for d in range(DAYS)]
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert (rec["coverage_state"], rec["omitted_subject_days"], rec["needs_acknowledgement"]) == (
        "available", 0, False)
    report = w.get(f"/cases/{w.case_id}/report", "user-a")
    assert [r["job_id"] for r in report["model"]["runs"]] == [job]


def test_every_model_feature_reports_unavailable_with_the_transport_code(model_down):
    w, job, case = model_down, model_down.job_id, model_down.case_id
    cands = w.get(f"/investigations/{job}/candidates", "user-a")["candidates"]
    cid = cands[0]["candidate"]["candidate_id"]
    states = {}
    v = w.ok("POST", f"/investigations/{job}/candidates/{cid}/review", "user-a")
    states["review"] = (v["state"], v["reason"], v["draft"])
    ev = w.get(f"/investigations/{job}/events", "user-a", window="2026-01-06", limit=1)["events"][0]["link"]
    kept = w.ok("POST", f"/investigations/{job}/findings", "user-a", headers={"Idempotency-Key": "f-down"}, json={
        "candidate_id": cid, "reason": "reason-f",
        "evidence": [{k: ev[k] for k in ("source_id", "source_event_id", "raw_locator")}]})
    fid = kept["finding"]["finding_id"]
    assert kept["finding"]["model_provenance"] is None and kept["review_state"] == "unavailable"
    v = w.ok("POST", f"/findings/{fid}/challenge", "user-a", json={"base_version": 1})
    states["challenge"] = (v["record"]["model"]["state"], v["record"]["model"]["reason"], v["record"]["model"]["draft"])
    assert v["record"]["outcomes"][0]["deterministic"]["outcome"] == "passed"  # deterministic checks still run
    v = w.ok("POST", f"/investigations/{job}/compare-subjects", "user-a", json={"subjects": list(A),
                                                                                "narrative": True})
    assert v["state"] == "available" and [s["subject_ref"] for s in v["subjects"]] == list(A)
    states["narrative"] = (v["narrative"]["state"], v["narrative"]["reason"], v["narrative"].get("text"))
    v = w.ok("POST", "/assistant/plan", "user-a", json={"case_id": case, "request": "plan-request-1"})
    states["plan"] = (v["state"], v["reason"], v["proposal"])
    v = w.ok("POST", "/assistant/ask", "user-a", json={"case_id": case, "job_id": job, "question": "question-1"})
    states["ask"] = (v["state"], v["reason"], v["answer"])
    v = w.ok("POST", "/rules/proposals", "user-a", json={"request": "rule-request-1"})
    states["rule"] = (v["state"], v["reason"], v["proposal"])
    bad = {k: s for k, s in states.items() if s[0] != "unavailable" or s[1] not in TRANSPORT or s[2] is not None}
    assert bad == {}, bad
    # The finding is unchanged by the failed model calls; nothing was invented.
    f = w.get(f"/findings/{fid}", "user-a")["finding"]
    assert f["version"] == 1 and [c["text"] for c in f["claims"]] == ["reason-f"]


def test_model_connection_test_reports_the_failure_and_status_stays_configured(model_down):
    w = model_down
    view = w.ok("POST", "/settings/models/prov-1/test", "admin-1")
    assert view["connection"]["state"] == view["probe"]["outcome"] == "failed" and view["connection"]["code"]
    assert view["probe"]["models_listed"] is None  # unknown, not zero
    status = w.ok("GET", "/inference/status", "user-a")
    ctx = next(t for t in status["tasks"] if t["task"] == "discovery.context")
    assert (ctx["state"], ctx["primary"]["probe"]) == ("configured", "failed")


# Source disconnected mid-run ----------------------------------------------------------------------------------

def test_source_disconnected_mid_run_is_a_gap_then_resumes_after_reconnect(tmp_path):
    w = build(tmp_path)
    case = w.case("user-a")
    job, _ = w.launch("user-a", case, w.scope("user-a", case))
    w.flaky.down_days = {at(d).date() for d in range(4, DAYS)}  # the source goes away after day 3
    row = w.run(job)
    assert row["state"] == "partial" and "4 windows failed and not committed" in row["reason"]

    tl = w.get(f"/investigations/{job}/timeline", "user-a")["days"]
    assert [(d["state"], d["events"]) for d in tl] == (
        [("examined", expected(A, d)) for d in range(4)] + [("not_committed", None)] * 4)  # gaps, never zero
    subj = w.get(f"/investigations/{job}/subjects", "user-a")["subjects"]
    assert {(s["subject_ref"], s["state"], s["windows_not_committed"]) for s in subj} == {
        ("subj-a", "stopped", 4), ("subj-b", "stopped", 4)}
    (status,) = w.get("/sources/status", "user-a")
    assert (status["state"], status["last_failure_code"]) == ("disconnected", "SourceDown")
    assert status["last_success_at"] is not None and status["last_success_at"] < status["last_failure_at"]
    assert [i["job_id"] for i in status["investigations"]] == [job]
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert rec["needs_acknowledgement"] is True and rec["sources"][0]["omitted_by_cause"] == {"source_failure": 8}
    assert [(p["start"][:10], p["end"][:10], p["cause"]) for p in rec["omitted_periods"]] == [
        ("2026-01-05", "2026-01-09", "source_failure")]
    control = w.get(f"/investigations/{job}/control", "user-a")
    assert control["can_resume"] is True and control["windows_committed"] == 4

    # Still disconnected: a resume ends partial again and commits nothing new (no false completion).
    w.resume("user-a", job)
    row = w.run(job)
    assert (row["state"], row["windows_committed"]) == ("partial", 4)

    w.flaky.down_days = set()  # reconnected
    before = dict(w.flaky.calls)
    w.resume("user-a", job)
    row = w.run(job)
    assert (row["state"], row["windows_committed"]) == ("complete", DAYS)
    assert w.flaky.calls["stream_pages"] - before["stream_pages"] == 4  # only the missing days are read
    tl = w.get(f"/investigations/{job}/timeline", "user-a")["days"]
    assert [(d["state"], d["events"]) for d in tl] == [("examined", expected(A, d)) for d in range(DAYS)]
    (status,) = w.get("/sources/status", "user-a")
    assert status["state"] == "connected" and status["last_failure_code"] == "SourceDown"  # history kept
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert (rec["omitted_subject_days"], rec["needs_acknowledgement"]) == (0, False)
    assert w.count("SELECT count(*) FROM checkpoints WHERE job_id = ?", job) == DAYS  # no window twice
