"""21A acceptance: expired references.

A completed run under a one-day checkpoint retention (test value, P-007) with a kept finding citing two events,
one of them preserved through the two-step preservation flow, and a retained daily summary. The site retention
purge then expires the run data and the app restarts. Findings still open; evidence shows preserved versus
unresolved; summaries, correlation, timeline and reconciliation report `expired` instead of reconstructing; the
report renders the unresolved states and sign-off requires acknowledging the expired coverage.

Structural fixtures only (see _acceptance_world)."""

from datetime import UTC, datetime

import pytest
from _acceptance_world import DAY, build

from argus.db import purge_expired

pytestmark = pytest.mark.acceptance


def _ref(link: dict) -> dict:
    return {k: link[k] for k in ("source_id", "source_event_id", "raw_locator")}


@pytest.fixture(scope="module")
def expired(tmp_path_factory):
    w = build(tmp_path_factory.mktemp("expired"), retention_days=1)
    w.case_id = case = w.case("user-a")
    w.job_id = job = w.launch("user-a", case, w.scope("user-a", case))[0]
    assert w.run(job)["state"] == "complete"
    cid = w.get(f"/investigations/{job}/candidates", "user-a")["candidates"][0]["candidate"]["candidate_id"]
    events = w.get(f"/investigations/{job}/events", "user-a", window="2026-01-06", limit=2)["events"]
    w.refs = [_ref(e["link"]) for e in events]
    kept = w.ok("POST", f"/investigations/{job}/findings", "user-a", headers={"Idempotency-Key": "f-1"},
                json={"candidate_id": cid, "reason": "reason-f", "evidence": w.refs})
    w.fid = kept["finding"]["finding_id"]
    req = w.ok("POST", f"/cases/{case}/preservation-requests", "user-a", json={
        "job_id": job, "ref": w.refs[0], "reason": "reason-p"})
    w.preserved = w.ok("POST", f"/preservation-requests/{req['request_id']}/authorize", "approver-1", json={})
    assert w.preserved["state"] == "preserved"
    day = w.get(f"/investigations/{job}/summaries", "user-a", level="daily", subject="subj-a")["summaries"][0]
    w.retained = w.ok("POST", f"/investigations/{job}/summaries/{day['summary_id']}/retain", "user-a",
                      json={"reason": "reason-r"})
    w.before = {"checkpoints": w.count("SELECT count(*) FROM checkpoints WHERE job_id = ?", job),
                "findings": w.count("SELECT count(*) FROM findings")}
    with w.db.transaction() as conn:  # the site retention purge, run as the worker runs it
        w.purged = purge_expired(conn, datetime.now(UTC) + 3 * DAY)
    w.restart()
    w.login()  # the purge also expired the old sessions
    return w


def test_purge_removed_run_data_only(expired):
    w = expired
    assert w.purged["checkpoints"] == w.before["checkpoints"] == 8
    assert w.purged["findings"] == w.purged["retained_evidence"] == 0
    assert w.count("SELECT count(*) FROM findings") == w.before["findings"] == 1


def test_finding_reopens_after_expiry_and_restart(expired):
    w = expired
    f = w.get(f"/findings/{w.fid}", "user-a")["finding"]
    assert f["version"] == 1 and f["event_refs"] == w.refs and [c["text"] for c in f["claims"]] == ["reason-f"]
    listed = w.ok("GET", f"/cases/{w.case_id}/findings", "user-a")
    assert [x["finding"]["finding_id"] for x in listed] == [w.fid]


def test_evidence_shows_preserved_versus_unresolved(expired):
    w = expired
    refs = {i["ref"]["raw_locator"]: i for i in w.get(f"/cases/{w.case_id}/references", "user-a")["items"]}
    first, second = refs[w.refs[0]["raw_locator"]], refs[w.refs[1]["raw_locator"]]
    assert first["state"] == "preserved" and first["preserved"]["evidence_id"] == w.preserved["evidence_id"]
    assert (second["state"], second["reason"], second["event"]) == ("unresolved", "run_data_expired", None)
    body = w.get(f"/evidence/{w.preserved['evidence_id']}", "user-a")
    assert body["body"]["fields"]["subject_ref"] == "subj-a"  # the preserved excerpt outlives the run data
    live = {i["ref"]["raw_locator"]: i for i in w.get(f"/findings/{w.fid}/evidence", "user-a")["items"]}
    first, second = live[w.refs[0]["raw_locator"]], live[w.refs[1]["raw_locator"]]
    # the finding's evidence trail agrees with the references view: preserved, with why the lookup failed
    assert (first["status"], first["reason"], first["evidence_id"]) == ("preserved", "run_data_expired",
                                                                        w.preserved["evidence_id"])
    assert (second["status"], second["reason"], second["event"]) == ("expired", "run_data_expired", None)


def test_run_derived_views_report_expired_not_reconstructed(expired):
    w, job = expired, expired.job_id
    assert w.get(f"/investigations/{job}/timeline", "user-a")["state"] == "expired"
    s = w.get(f"/investigations/{job}/summaries", "user-a", level="daily", subject="subj-a")
    assert (s["state"], s["reason"], s["summaries"]) == ("expired", "run_data_expired", [])
    corr = w.get(f"/investigations/{job}/correlation/links", "user-a", source="src-1",
                 event_id=w.refs[0]["source_event_id"])
    assert (corr["state"], corr["links"]) == ("expired", [])
    assert w.get(f"/investigations/{job}/candidates", "user-a")["state"] == "expired"
    assert w.get(f"/investigations/{job}/deviations", "user-a")["state"] == "expired"
    ev = w.get(f"/investigations/{job}/events", "user-a")
    assert (ev["state"], ev["events"], ev["matched_total"]) == ("expired", [], None)
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert (rec["coverage_state"], rec["omitted_subject_days"], rec["needs_acknowledgement"]) == (
        "expired", None, True)
    # the retained daily summary keeps its integrity hash and outlives the run data
    kept = w.get(f"/evidence/{w.retained['evidence_id']}", "user-a")
    assert kept["sha256"] == w.retained["sha256"]


def test_challenge_after_expiry_labels_claims_unresolved(expired):
    w = expired
    v = w.ok("POST", f"/findings/{w.fid}/challenge", "user-a", json={"base_version": 1})
    assert {(r["state"], r["reason"]) for r in v["record"]["refs"]} == {
        ("preserved", "run_data_expired"), ("unresolved", "run_data_expired")}
    assert v["record"]["outcomes"][0]["final"] == "unresolved"
    assert v["record"]["model"]["state"] == "unavailable"  # no model route configured: nothing invented


def test_report_renders_unresolved_states_and_sign_off_needs_acknowledgement(expired):
    w, case = expired, expired.case_id
    draft = w.get(f"/cases/{case}/report", "user-a")
    (finding,) = draft["model"]["findings"]
    states = {e["ref"]["raw_locator"]: (e["state"], e["intact"]) for e in finding["evidence"]}
    assert states == {w.refs[0]["raw_locator"]: ("preserved", True), w.refs[1]["raw_locator"]: ("unresolved", None)}
    r = w.call("POST", f"/cases/{case}/reports", "user-a", json={"statement": "statement-1",
                                                                 "content_sha256": draft["content_sha256"]})
    assert (r.status_code, r.json()["code"]) == (409, "reconciliation_unacknowledged")
    draft = w.get(f"/cases/{case}/report", "user-a")  # the latest version (the challenge added one)
    version = w.ok("POST", f"/cases/{case}/reports", "user-a", json={
        "statement": "statement-1", "content_sha256": draft["content_sha256"], "reconciliation_acknowledged": True})
    export = w.ok("POST", f"/reports/{version['version_id']}/exports", "user-a", json={"format": "html"})
    html = w.call("GET", f"/exports/{export['export_id']}", "user-a")
    assert html.status_code == 200 and "unresolved" in html.text and "<script" not in html.text.lower()
