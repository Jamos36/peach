"""17A case management: owner and membership rules, immediate denial after removal (findings, live evidence,
preserved evidence, alerts, references, exports), outcome and audited reopening, append-only dated notes and admin
owner assignment without case content. Structural fixtures only (opaque tokens, inline rows)."""

import sqlite3

import pytest
from test_discovery_api import ANALYTICS, API, DAY, at, dev, make_env

from argus.analytics.store import store
from argus.auth import create_session
from argus.db import ts

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts", "reports"})
REF2 = {"source_id": "src-1", "raw_locator": "row:2"}
REF3 = {"source_id": "src-1", "raw_locator": "row:3"}


def uid(e, name):
    with e.db.transaction() as conn:
        return conn.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()[0]


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.app.state.alert_publisher = None
    with e.db.transaction() as conn:
        admin = conn.execute("SELECT id FROM users WHERE username = 'admin-1'").fetchone()[0]
        e.h["admin-1"] = {"Authorization": f"Bearer {create_session(conn, admin, DAY)}"}
    e.a, e.b, e.approver = uid(e, "user-a"), uid(e, "user-b"), uid(e, "approver-1")
    return e


def finding(e, refs=(REF2, REF3), key="k-1"):
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5)))
    cid = e.c.get(f"{API}/investigations/{e.job}/candidates", headers=e.h["user-a"]).json()[
        "candidates"][0]["candidate"]["candidate_id"]
    r = e.c.post(f"{API}/investigations/{e.job}/findings", json={"candidate_id": cid, "reason": "reason-f",
                                                                 "evidence": list(refs)},
                 headers={**e.h["user-a"], "Idempotency-Key": key})
    assert r.status_code in (200, 201), r.json()
    return r.json()["finding"]["finding_id"]


def alert(e):
    r = e.c.post(f"{API}/alerts", json={"job_id": e.job, "evidence": [REF2], "reason": "reason-1",
                                        "period": {"start": at(3).isoformat(), "end": at(4).isoformat()}},
                 headers=e.h["user-a"])
    assert r.status_code == 201, r.json()
    return r.json()["alert_id"]


def detail(e, user="user-a"):
    return e.c.get(f"{API}/cases/{e.case}", headers=e.h[user])


def post(e, path, body=None, user="user-a"):
    return e.c.post(f"{API}/cases/{e.case}/{path}", json=body or {}, headers=e.h[user])


def audit_actions(e, action):
    with e.db.transaction() as conn:
        return [tuple(r) for r in conn.execute("SELECT actor, outcome FROM audit WHERE action = ? ORDER BY id",
                                               (action,))]


# Owner and membership ------------------------------------------------------------------------------------------

def test_case_detail_shows_owner_members_outcome_and_creation(env):
    d = detail(env).json()
    assert d["owner_id"] == env.a and d["owner_name"] == "user-a" and d["outcome"] == "open"
    assert [(m["username"], m["owner"]) for m in d["members"]] == [("user-a", True)]
    assert [h["kind"] for h in d["history"]] == ["created"] and d["notes"] == []
    assert detail(env, "user-b").status_code == 404  # not a member: same answer as a missing case
    listed = env.c.get(f"{API}/cases", headers=env.h["user-a"]).json()
    assert listed[0]["outcome"] == "open"


def test_owner_adds_and_removes_members_and_others_cannot(env):
    cands = env.c.get(f"{API}/cases/{env.case}/member-candidates", headers=env.h["user-a"]).json()
    assert [c["username"] for c in cands] == ["user-b"]  # admin and approver accounts are never members
    r = post(env, "members", {"user_id": env.b})
    assert r.status_code == 201 and {m["username"] for m in r.json()["members"]} == {"user-a", "user-b"}
    assert post(env, "members", {"user_id": env.b}).status_code == 201  # idempotent
    assert detail(env, "user-b").status_code == 200
    # A member who is not the owner manages nothing.
    assert post(env, "members", {"user_id": env.a}, user="user-b").json()["code"] == "owner_required"
    gone = env.c.delete(f"{API}/cases/{env.case}/members/{env.a}", headers=env.h["user-b"])
    assert gone.status_code == 403 and gone.json()["code"] == "owner_required"
    for other in (env.approver, uid(env, "admin-1")):
        assert post(env, "members", {"user_id": other}).json()["code"] == "not_eligible"
    assert post(env, "members", {"user_id": "user-x"}).json()["code"] == "user_not_found"
    own = env.c.delete(f"{API}/cases/{env.case}/members/{env.a}", headers=env.h["user-a"])
    assert own.status_code == 409 and own.json()["code"] == "owner_is_member"
    r = env.c.delete(f"{API}/cases/{env.case}/members/{env.b}", headers=env.h["user-a"])
    assert r.status_code == 200 and [m["username"] for m in r.json()["members"]] == ["user-a"]
    assert [h["kind"] for h in r.json()["history"]] == ["created", "member_added", "member_removed"]
    assert audit_actions(env, "case.member_add")[0] == (env.a, "granted")
    assert (env.b, "owner_required") in audit_actions(env, "case.member_add")


def test_ownership_transfer_needs_a_member_analyst(env):
    assert post(env, "owner", {"user_id": env.b}).json()["code"] == "not_a_member"
    post(env, "members", {"user_id": env.b})
    r = post(env, "owner", {"user_id": env.b})
    assert r.status_code == 200 and r.json()["owner_id"] == env.b
    assert {m["username"]: m["owner"] for m in r.json()["members"]} == {"user-a": False, "user-b": True}
    assert post(env, "outcome", {"outcome": "closed_unsubstantiated"}).json()["code"] == "owner_required"
    assert post(env, "outcome", {"outcome": "closed_unsubstantiated"}, user="user-b").status_code == 200


def test_removing_a_member_blocks_every_case_bound_read_with_the_same_session(env):
    fid = finding(env)
    aid = alert(env)
    with env.db.transaction() as conn:
        conn.execute("INSERT INTO retained_evidence (id, case_id, ref_json, retained_by, reason, retained_at, sha256) "
                     "VALUES ('ret-1', ?, '{}', ?, 'reason-r', ?, ?)",
                     (env.case, env.a, ts(at(0)), "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"))
        conn.execute("INSERT INTO exports (id, case_id, created_by, format, created_at) VALUES ('exp-1', ?, ?, 'csv', "
                     "?)", (env.case, env.a, ts(at(0))))
    post(env, "members", {"user_id": env.b})
    paths = [f"/findings/{fid}", f"/findings/{fid}/evidence", f"/alerts/{aid}", f"/alerts/{aid}/evidence",
             f"/cases/{env.case}", f"/cases/{env.case}/references", f"/cases/{env.case}/preserved",
             "/evidence/ret-1", f"/cases/{env.case}/alerts"]
    for p in paths:
        assert env.c.get(f"{API}{p}", headers=env.h["user-b"]).status_code == 200, p
    # In scope; this row has no signed report version to render (17B exports are tested in test_reports_api).
    assert env.c.get(f"{API}/exports/exp-1", headers=env.h["user-b"]).status_code == 410
    assert env.c.delete(f"{API}/cases/{env.case}/members/{env.b}", headers=env.h["user-a"]).status_code == 200
    for p in [*paths, "/exports/exp-1"]:
        r = env.c.get(f"{API}{p}", headers=env.h["user-b"])
        assert r.status_code == 404 and r.json()["code"] == "not_found", p
    assert env.c.post(f"{API}/evidence/ret-1/verify", headers=env.h["user-b"]).status_code == 404
    with env.db.transaction() as conn:
        denied = conn.execute("SELECT count(*) FROM audit WHERE actor = ? AND outcome = 'denied'",
                              (env.b,)).fetchone()[0]
    assert denied >= len(paths)
    assert env.c.get(f"{API}/findings/{fid}", headers=env.h["user-a"]).status_code == 200


# Outcome, reopen and notes -------------------------------------------------------------------------------------

def test_outcome_and_reopen_are_owner_only_reasoned_and_audited(env):
    assert post(env, "outcome", {"outcome": "closed_other"}).json()["code"] == "note_required"
    assert post(env, "outcome", {"outcome": "closed_unknown"}).status_code == 422
    assert post(env, "reopen", {"reason": "reason-o"}).json()["code"] == "case_open"
    r = post(env, "outcome", {"outcome": "closed_substantiated", "note": "note-c"})
    assert r.status_code == 200 and r.json()["outcome"] == "closed_substantiated"
    assert r.json()["outcome_note"] == "note-c" and r.json()["outcome_at"]
    assert post(env, "outcome", {"outcome": "closed_other", "note": "n"}).json()["code"] == "case_closed"
    assert post(env, "reopen", {"reason": ""}).status_code == 422
    r = post(env, "reopen", {"reason": "reason-o"})
    assert r.status_code == 200 and r.json()["outcome"] == "open" and r.json()["outcome_note"] is None
    hist = [(h["kind"], h["detail"], h["actor_name"]) for h in r.json()["history"]]
    assert hist[1:] == [("closed", "closed_substantiated: note-c", "user-a"), ("reopened", "reason-o", "user-a")]
    assert audit_actions(env, "case.close") == [(env.a, "note_required"), (env.a, "granted"), (env.a, "case_closed")]
    assert audit_actions(env, "case.reopen") == [(env.a, "case_open"), (env.a, "granted")]
    assert post(env, "outcome", {"outcome": "closed_other", "note": "note-2"}).status_code == 200


def test_notes_are_dated_append_only_and_corrected_by_new_notes(env):
    r = post(env, "notes", {"text": "note-1"})
    assert r.status_code == 201
    n1 = r.json()["notes"][0]
    assert n1["author_name"] == "user-a" and n1["created_at"] and n1["corrects"] is None
    r = post(env, "notes", {"text": "note-1b", "corrects": n1["note_id"]})
    assert [(n["text"], n["corrects"]) for n in r.json()["notes"]] == [("note-1", None), ("note-1b", n1["note_id"])]
    assert post(env, "notes", {"text": "x", "corrects": 999}).json()["code"] == "note_not_found"
    assert post(env, "notes", {"text": "   "}).json()["code"] == "text_required"
    assert post(env, "notes", {"text": "x"}, user="user-b").status_code == 404
    with env.db.transaction() as conn:
        for sql in ("UPDATE case_notes SET text = 'changed'", "DELETE FROM case_notes"):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
    assert [n["text"] for n in detail(env).json()["notes"]] == ["note-1", "note-1b"]


# Admin -------------------------------------------------------------------------------------------------------

def test_admin_assigns_an_owner_without_case_content(env):
    listed = env.c.get(f"{API}/admin/cases", headers=env.h["admin-1"]).json()
    assert listed == [{"case_id": env.case, "owner_id": env.a, "owner_name": "user-a", "owner_is_analyst": True,
                       "members": 1, "outcome": "open", "created_at": listed[0]["created_at"]}]
    assert "title" not in listed[0]
    assert env.c.get(f"{API}/admin/cases", headers=env.h["user-a"]).status_code == 403
    r = env.c.post(f"{API}/admin/cases/{env.case}/owner", json={"user_id": env.approver}, headers=env.h["admin-1"])
    assert r.json()["code"] == "not_eligible"
    # Sentinel L1: only an existing analyst member can be made owner; an admin cannot hand case content to an
    # account of their choosing
    r = env.c.post(f"{API}/admin/cases/{env.case}/owner", json={"user_id": env.b}, headers=env.h["admin-1"])
    assert r.status_code == 409 and r.json()["code"] == "not_a_member"
    assert detail(env, "user-b").status_code == 404
    env.c.post(f"{API}/cases/{env.case}/members", json={"user_id": env.b}, headers=env.h["user-a"])
    r = env.c.post(f"{API}/admin/cases/{env.case}/owner", json={"user_id": env.b}, headers=env.h["admin-1"])
    assert r.status_code == 200 and r.json()["owner_id"] == env.b and r.json()["members"] == 2
    assert detail(env, "user-b").json()["history"][-1]["detail"] == "admin_assignment"
    # The admin reads no case content.
    assert detail(env, "admin-1").status_code == 403
    assert env.c.get(f"{API}/cases/{env.case}/findings", headers=env.h["admin-1"]).status_code == 403
