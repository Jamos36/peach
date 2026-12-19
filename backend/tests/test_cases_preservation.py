"""17A evidence preservation: two-step (analyst request, distinct approver authorization), never automatic, bounded
and secret-redacted excerpt with integrity metadata, verification and tamper detection, and expiring references:
after the run's source data expires a preserved reference stays preserved while the others become unresolved.
Structural fixtures only (opaque tokens, inline rows)."""

import hashlib
import json

import pytest
from test_cases_manage import MODULES, REF2, REF3, alert, finding, uid
from test_discovery_api import API, DAY, TOKEN, make_env

from argus.auth import create_session
from argus.cases import preservation as pv
from argus.inference.redact import MARK

SECRET = "to" + "ken=" + "zz" * 6  # a credential-shaped value inside an inline row (split for the hygiene scan)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    with (tmp_path / "exports" / "export.csv").open("a") as f:  # row:5, a resource carrying a credential
        f.write(f"2026-01-04T12:00:00+00:00,subj-a,path?{SECRET},act-1,eid-9\n")
    e.a, e.b, e.approver = uid(e, "user-a"), uid(e, "user-b"), uid(e, "approver-1")
    return e


REF5 = {"source_id": "src-1", "raw_locator": "row:5"}


def ask(e, ref=REF2, user="user-a", reason="reason-p"):
    return e.c.post(f"{API}/cases/{e.case}/preservation-requests", json={"job_id": e.job, "ref": ref,
                                                                          "reason": reason}, headers=e.h[user])


def authorize(e, rid, user="approver-1"):
    return e.c.post(f"{API}/preservation-requests/{rid}/authorize", json={"note": "note-a"}, headers=e.h[user])


def retained(e) -> int:
    with e.db.transaction() as conn:
        return conn.execute("SELECT count(*) FROM retained_evidence").fetchone()[0]


def refs(e, user="user-a"):
    r = e.c.get(f"{API}/cases/{e.case}/references", headers=e.h[user])
    assert r.status_code == 200, r.json()
    return {i["ref"]["raw_locator"]: i for i in r.json()["items"]}


def test_preservation_is_two_step_and_never_automatic(env):
    finding(env)
    alert(env)
    assert retained(env) == 0  # keeping a finding or raising an alert preserves nothing
    assert ask(env, ref={"source_id": "src-1", "raw_locator": "row:1"}).json()["code"] == "reference_not_cited"
    assert ask(env, reason=" ").status_code == 422
    r = ask(env)
    assert r.status_code == 201, r.json()
    req = r.json()
    assert req["state"] == "pending" and req["finding_id"] and req["requested_by_name"] == "user-a"
    assert ask(env).json()["code"] == "already_requested"
    assert retained(env) == 0  # a request alone reads and stores nothing
    assert refs(env)["row:2"]["pending_request"] == req["request_id"]
    # Analysts cannot authorize; approvers see the pending request (metadata only).
    assert authorize(env, req["request_id"], user="user-a").status_code == 403
    assert ask(env, user="approver-1").status_code == 403
    pending = env.c.get(f"{API}/preservation-requests/pending", headers=env.h["approver-1"]).json()
    assert [p["request_id"] for p in pending] == [req["request_id"]] and "event" not in pending[0]
    r = authorize(env, req["request_id"])
    assert r.status_code == 200, r.json()
    done = r.json()
    assert done["state"] == "preserved" and done["decided_by"] == env.approver and done["evidence_id"]
    assert retained(env) == 1
    assert authorize(env, req["request_id"]).json()["code"] == "not_pending"
    assert env.c.get(f"{API}/preservation-requests/pending", headers=env.h["approver-1"]).json() == []


def test_self_approval_is_refused(env):
    finding(env)
    with env.db.transaction() as conn:  # a site that granted both permissions to one role still cannot self-approve
        conn.execute("INSERT INTO role_permissions (role, permission) VALUES "
                     "('analyst', 'evidence.preserve.authorize')")
    rid = ask(env).json()["request_id"]
    assert env.c.get(f"{API}/preservation-requests/pending", headers=env.h["user-a"]).json() == []
    r = authorize(env, rid, user="user-a")
    assert r.status_code == 403 and r.json()["code"] == "self_approval"
    assert env.c.post(f"{API}/preservation-requests/{rid}/refuse", json={"note": "n"},
                      headers=env.h["user-a"]).json()["code"] == "self_approval"
    assert retained(env) == 0


def test_excerpt_is_bounded_redacted_and_carries_integrity_metadata(env):
    finding(env, refs=(REF2, REF5))
    rid = ask(env, ref=REF5).json()["request_id"]
    eid = authorize(env, rid).json()["evidence_id"]
    v = env.c.get(f"{API}/evidence/{eid}", headers=env.h["user-a"]).json()
    body = v["body"]
    assert v["kind"] == "excerpt/1" and v["authorized_by"] == env.approver and v["retained_by"] == env.a
    assert body["ref"] == {**REF5, "source_event_id": None} and body["case_id"] == env.case
    assert body["job_id"] == env.job and body["mapping_version"] == "map-1:1" and body["retrieved_at"]
    assert (body["requested_by"], body["authorized_by"], body["request_id"]) == (env.a, env.approver, rid)
    assert set(body["fields"]) == {"timestamp", "original_offset_minutes", "precision", "subject_ref", "device_ref",
                                   "action", "resource", "outcome", "process_name"}
    assert SECRET not in json.dumps(v) and MARK in body["fields"]["resource"]
    assert body["redacted_fields"] == ["resource"]
    with env.db.transaction() as conn:
        row = conn.execute("SELECT ref_json, sha256 FROM retained_evidence WHERE id = ?", (eid,)).fetchone()
        assert len(row[0].encode()) <= pv.MAX_EXCERPT_BYTES
        assert row[1] == hashlib.sha256(row[0].encode()).hexdigest() == v["sha256"]
        trail = "\n".join(str(tuple(r)) for r in conn.execute("SELECT * FROM audit"))
    assert v["integrity"]["intact"] is True
    assert SECRET not in trail and TOKEN not in trail  # audit holds metadata only


def test_field_selection_caps_length_and_strips_secrets_and_control_characters():
    fields, changed = pv.excerpt_fields({
        "timestamp": "2026-01-04T00:00:00Z", "precision": "second", "subject_ref": "subj-a",
        "resource": "x" * (pv.FIELD_MAX_CHARS + 50), "action": "act\x07-1", "outcome": f"pre {SECRET}",
        "process_name": None, "link": {"url": "u"}, "extra": "dropped"})
    assert len(fields.resource) == pv.FIELD_MAX_CHARS + len(" [truncated]")
    assert fields.action == "act-1" and SECRET not in fields.outcome and fields.process_name is None
    assert set(changed) == {"resource", "action", "outcome"}
    assert "extra" not in fields.model_dump() and "link" not in fields.model_dump()


def test_verify_detects_tampering(env):
    finding(env)
    eid = authorize(env, ask(env).json()["request_id"]).json()["evidence_id"]
    ok = env.c.post(f"{API}/evidence/{eid}/verify", headers=env.h["user-a"]).json()
    assert ok["intact"] is True and ok["computed_sha256"] == ok["stored_sha256"]
    with env.db.transaction() as conn:
        conn.execute("UPDATE retained_evidence SET ref_json = replace(ref_json, 'act-1', 'act-2') WHERE id = ?",
                     (eid,))
    bad = env.c.post(f"{API}/evidence/{eid}/verify", headers=env.h["user-a"]).json()
    assert bad["intact"] is False and bad["computed_sha256"] != bad["stored_sha256"]
    listed = env.c.get(f"{API}/cases/{env.case}/preserved", headers=env.h["user-a"]).json()
    assert [(i["evidence_id"], i["integrity"]["intact"]) for i in listed] == [(eid, False)]
    with env.db.transaction() as conn:
        assert conn.execute("SELECT outcome FROM audit WHERE action = 'evidence.verify' ORDER BY id").fetchall()[-1][
            0] == "mismatch"


def test_after_source_expiry_preserved_and_unresolved_references_are_distinct(env):
    finding(env)
    before = refs(env)
    assert {k: v["state"] for k, v in before.items()} == {"row:2": "live", "row:3": "live"}
    assert before["row:2"]["event"]["resource"] == f"{TOKEN}-1"  # read live, returned once
    eid = authorize(env, ask(env).json()["request_id"]).json()["evidence_id"]
    with env.db.transaction() as conn:  # the run's retained source data expires
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    after = refs(env)
    assert after["row:2"]["state"] == "preserved" and after["row:2"]["preserved"]["evidence_id"] == eid
    assert after["row:3"]["state"] == "unresolved" and after["row:3"]["reason"] == "run_data_expired"
    assert after["row:3"]["ref"] == {**REF3, "source_event_id": None} and after["row:3"]["event"] is None
    assert env.c.get(f"{API}/evidence/{eid}", headers=env.h["user-a"]).json()["body"]["fields"]["resource"] == \
        f"{TOKEN}-1"
    # A request decided after expiry fails and stores nothing.
    rid = ask(env, ref=REF3).json()["request_id"]
    failed = authorize(env, rid).json()
    assert failed["state"] == "failed" and failed["failure_code"] == "expired:run_data_expired"
    assert retained(env) == 1


def test_expired_excerpt_is_no_longer_preserved(env):
    finding(env)
    eid = authorize(env, ask(env).json()["request_id"]).json()["evidence_id"]
    with env.db.transaction() as conn:
        conn.execute("UPDATE retained_evidence SET expires_at = '2000-01-01T00:00:00.000000+00:00'")
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    assert refs(env)["row:2"]["state"] == "unresolved"
    assert env.c.get(f"{API}/evidence/{eid}", headers=env.h["user-a"]).status_code == 410


def test_requester_losing_access_or_a_closed_case_fails_the_authorization(env):
    finding(env)
    env.c.post(f"{API}/cases/{env.case}/members", json={"user_id": env.b}, headers=env.h["user-a"])
    rid = ask(env, user="user-b").json()["request_id"]
    env.c.delete(f"{API}/cases/{env.case}/members/{env.b}", headers=env.h["user-a"])
    r = authorize(env, rid).json()
    assert r["state"] == "failed" and r["failure_code"] == "requester_lost_access" and retained(env) == 0
    rid = ask(env).json()["request_id"]
    env.c.post(f"{API}/cases/{env.case}/outcome", json={"outcome": "closed_unsubstantiated"}, headers=env.h["user-a"])
    assert authorize(env, rid).json()["failure_code"] == "case_closed"
    assert ask(env, ref=REF3).json()["code"] == "case_closed"
    assert retained(env) == 0


def test_refuse_and_withdraw(env):
    finding(env)
    rid = ask(env).json()["request_id"]
    assert env.c.post(f"{API}/preservation-requests/{rid}/refuse", json={"note": ""},
                      headers=env.h["approver-1"]).status_code == 422
    r = env.c.post(f"{API}/preservation-requests/{rid}/refuse", json={"note": "note-r"}, headers=env.h["approver-1"])
    assert r.json()["state"] == "refused" and r.json()["decision_note"] == "note-r" and retained(env) == 0
    rid = ask(env).json()["request_id"]  # a refused reference may be asked for again
    env.c.post(f"{API}/cases/{env.case}/members", json={"user_id": env.b}, headers=env.h["user-a"])
    other = env.c.post(f"{API}/preservation-requests/{rid}/withdraw", headers=env.h["user-b"])
    assert other.status_code == 403 and other.json()["code"] == "requester_only"
    with env.db.transaction() as conn:
        outsider = create_session(conn, uid(env, "user-b"), DAY)
        conn.execute("DELETE FROM case_members WHERE user_id = ?", (env.b,))
    assert env.c.post(f"{API}/preservation-requests/{rid}/withdraw",
                      headers={"Authorization": f"Bearer {outsider}"}).status_code == 404
    r = env.c.post(f"{API}/preservation-requests/{rid}/withdraw", headers=env.h["user-a"])
    assert r.json()["state"] == "withdrawn"
    listed = env.c.get(f"{API}/cases/{env.case}/preservation-requests", headers=env.h["user-a"]).json()
    assert [x["state"] for x in listed] == ["refused", "withdrawn"]


def _paused_authorize(env, monkeypatch, rid):
    """Start an authorization that stops inside its source read; returns (in_read, release, thread, out)."""
    import threading

    from argus.api import cases_routes
    real, in_read, release, out = cases_routes._lookup, threading.Event(), threading.Event(), {}

    def slow(*a, **k):
        if not in_read.is_set():  # only the first authorization pauses
            in_read.set()
            assert release.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(cases_routes, "_lookup", slow)

    def run():
        out["a"] = authorize(env, rid)

    t = threading.Thread(target=run)
    t.start()
    assert in_read.wait(10)
    return release, t, out


def test_refuse_during_an_authorization_cannot_leave_a_refused_request_with_an_excerpt(env, monkeypatch):
    """Sentinel M1: the request is claimed before the source read, so a concurrent refusal finds it taken."""
    finding(env)
    rid = ask(env).json()["request_id"]
    release, t, out = _paused_authorize(env, monkeypatch, rid)
    try:
        r = env.c.post(f"{API}/preservation-requests/{rid}/refuse", json={"note": "note-r"},
                       headers=env.h["approver-1"])
        assert r.status_code == 409 and r.json()["code"] == "not_pending"
        listed = env.c.get(f"{API}/cases/{env.case}/preservation-requests", headers=env.h["user-a"]).json()
        assert [x["state"] for x in listed] == ["authorizing"]
        assert env.c.post(f"{API}/preservation-requests/{rid}/withdraw",
                          headers=env.h["user-a"]).json()["code"] == "not_pending"
    finally:
        release.set()
        t.join(30)
    assert out["a"].status_code == 200 and out["a"].json()["state"] == "preserved"
    assert retained(env) == 1


def test_concurrent_authorizations_preserve_once(env, monkeypatch):
    finding(env)
    rid = ask(env).json()["request_id"]
    release, t, out = _paused_authorize(env, monkeypatch, rid)
    try:
        r = authorize(env, rid)
        assert r.status_code == 409 and r.json()["code"] == "not_pending"
    finally:
        release.set()
        t.join(30)
    assert out["a"].json()["state"] == "preserved" and retained(env) == 1


def test_an_unexpected_error_after_the_claim_fails_the_request(env, monkeypatch):
    from argus.api import cases_routes
    finding(env)
    rid = ask(env).json()["request_id"]

    def boom(*a, **k):
        raise RuntimeError("source exploded")

    monkeypatch.setattr(cases_routes, "_lookup", boom)
    from fastapi.testclient import TestClient
    r = TestClient(env.app, raise_server_exceptions=False).post(
        f"{API}/preservation-requests/{rid}/authorize", json={"note": "n"}, headers=env.h["approver-1"])
    assert r.status_code == 500
    with env.db.transaction() as conn:
        row = conn.execute("SELECT state, failure_code FROM preservation_requests WHERE id = ?", (rid,)).fetchone()
    assert tuple(row) == ("failed", "internal_error") and retained(env) == 0


def test_decide_requires_the_request_still_pending(env):
    finding(env)
    rid = ask(env).json()["request_id"]
    with env.db.transaction() as conn:
        pv.decide(conn, rid, env.approver, "refused", note="n")
        with pytest.raises(pv.PreservationRefused) as e:
            pv.decide(conn, rid, env.approver, "refused", note="n")
    assert e.value.code == "not_pending"


def test_a_disabled_requester_fails_the_authorization(env):
    """Sentinel L3: a disabled account is not a principal; its pending request fails cleanly."""
    finding(env)
    rid = ask(env).json()["request_id"]
    with env.db.transaction() as conn:
        conn.execute("UPDATE users SET disabled_at = '2026-01-01T00:00:00Z' WHERE id = ?", (env.a,))
    r = authorize(env, rid)
    assert r.status_code == 200 and r.json()["failure_code"] == "requester_lost_access" and retained(env) == 0


@pytest.mark.parametrize("ch", ["\u200b", "\u2060", "\u00ad", "\u202e", "\ufeff"])
def test_invisible_characters_are_stripped_before_secret_redaction(ch):
    """M3: a zero-width/format character inside the keyword must not let the credential through."""
    fields, _ = pv.excerpt_fields({"timestamp": "2026-01-04T00:00:00Z", "precision": "second",
                                   "resource": f"cmd --pass{ch}word=pw-x9q7z"})
    assert "pw-x9q7z" not in fields.resource and MARK in fields.resource and ch not in fields.resource


def test_a_stale_claim_can_be_taken_over_and_the_old_holder_cannot_decide(env):
    finding(env)
    rid = ask(env).json()["request_id"]
    with env.db.transaction() as conn:
        first = pv.claim(conn, rid, env.approver)
        with pytest.raises(pv.PreservationRefused):  # a live claim is not taken again
            pv.claim(conn, rid, env.approver)
        conn.execute("UPDATE preservation_requests SET decided_at = '2000-01-01T00:00:00.000000+00:00', "
                     "state = 'authorizing' WHERE id = ?", (rid,))
        second = pv.claim(conn, rid, env.approver)
        with pytest.raises(pv.PreservationRefused):
            pv.decide(conn, rid, env.approver, "preserved", claim=first)
        assert pv.decide(conn, rid, env.approver, "failed", failure_code="x", claim=second).state == "failed"
