"""17B reports API: one approved model per case, run or finding; drafts with a content hash; reviewer sign-off as an
immutable, hashed version; exports re-rendered and hash-checked on download with membership re-checked; redaction
applied to the model so excluded values never reach any format; non-members and other cases stay hidden.
Structural fixtures only (opaque tokens, a few inline rows) plus adversarial text markers."""

import csv
import hashlib
import io
import json
import sqlite3
from dataclasses import replace
from datetime import timedelta

import pytest
from _worker_support import queued_job
from test_cases_manage import REF2, REF3, alert, uid
from test_cases_preservation import ask, authorize
from test_discovery_api import ANALYTICS, API, TOKEN, dev, make_env

from argus.analytics.store import store
from argus.auth import create_session
from argus.cases import create_case
from argus.db import now_utc as _now
from argus.db import ts
from argus.reports import formats as rf
from argus.reports.render import md_escape

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts", "reports"})
EVIL = '=HYPERLINK("http://x.invalid/a","b") <script>alert(1)</script> [c](javascript:alert(2)) <img src=x>'
NOTE = "@SUM(1+1) note-zq <iframe src=x></iframe>"
RECO = "+recommend-zq\n# not a heading\n<b>bold</b>"


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.app.state.alert_publisher = None
    e.a, e.b = uid(e, "user-a"), uid(e, "user-b")
    return e


def keep_finding(e, reason=EVIL, refs=(REF2, REF3), key="k-1"):
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5)))
    cid = e.c.get(f"{API}/investigations/{e.job}/candidates", headers=e.h["user-a"]).json()[
        "candidates"][0]["candidate"]["candidate_id"]
    r = e.c.post(f"{API}/investigations/{e.job}/findings",
                 json={"candidate_id": cid, "reason": reason, "evidence": list(refs)},
                 headers={**e.h["user-a"], "Idempotency-Key": key})
    assert r.status_code in (200, 201), r.json()
    return r.json()["finding"]["finding_id"]


def draft(e, user="user-a", case=None, **params):
    return e.c.get(f"{API}/cases/{case or e.case}/report", params=params, headers=e.h[user])


def sign(e, sha, user="user-a", statement="statement-1", ack=True, **scope):
    body = {"statement": statement, "content_sha256": sha, "reconciliation_acknowledged": ack, **scope}  # 09C
    return e.c.post(f"{API}/cases/{e.case}/reports", json=body, headers=e.h[user])


def export(e, vid, fmt, user="user-a", **body):
    return e.c.post(f"{API}/reports/{vid}/exports", json={"format": fmt, **body}, headers=e.h[user])


def populated(e) -> str:
    fid = keep_finding(e)
    alert(e)
    assert e.c.post(f"{API}/cases/{e.case}/notes", json={"text": NOTE}, headers=e.h["user-a"]).status_code == 201
    r = e.c.put(f"{API}/cases/{e.case}/report/recommendations", json={"text": RECO}, headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    return fid


# Model and totals ----------------------------------------------------------------------------------------------

def test_draft_has_every_section_with_totals_recomputed_from_components(env):
    fid = populated(env)
    r = draft(env)
    assert r.status_code == 200, r.json()
    m = r.json()["model"]
    assert m["scope"] == {"kind": "case", "case_id": env.case, "job_id": None, "finding_id": None}
    assert m["period"]["basis"] == "runs" and m["case"]["title"] == "case-1"
    run = m["runs"][0]
    assert run["selection"] == {**run["selection"], "recorded": False, "method": "direct_launch"}
    assert run["policy"]["state"] == "available" and run["policy"]["label"] == "partial"
    assert run["policy"]["reasons"]
    src = run["coverage"][0]
    assert src["source_id"] == "src-1" and src["status"] in ("connected", "not_contacted", "disconnected")
    assert [w["state"] for w in src["windows"]] == ["examined"] and src["windows"][0]["events"] is None
    f = m["findings"][0]
    assert (f["finding_id"], f["version"]) == (fid, 1)
    assert [c["text"] for c in f["claims"]] == [EVIL]
    assert [(x["ref"]["raw_locator"], x["state"], x["checked"]) for x in f["evidence"]] == [
        ("row:2", "live", False), ("row:3", "live", False)]
    t = m["totals"]
    assert (t["runs"], t["sources"], t["findings"], t["claims"], t["event_refs"], t["evidence_live"],
            t["alerts"], t["notes"]) == (1, 1, 1, 1, 2, 2, 1, 1)
    assert t["alerts_by_status"] == {"draft": 1}
    assert t["events_examined"] is None  # the window has no measured count: unknown, never zero
    assert [n["text"] for n in m["notes"]] == [NOTE] and m["recommendations"] == RECO.strip()
    assert len(r.json()["content_sha256"]) == 64 and r.json()["rendered"] is None

    one = draft(env, finding_id=fid).json()["model"]
    assert one["scope"]["kind"] == "finding" and one["period"]["basis"] == "finding"
    assert one["totals"]["findings"] == 1 and one["recommendations"] is None  # recommendations are per scope
    job = draft(env, job_id=env.job).json()["model"]
    assert job["scope"] == {"kind": "job", "case_id": env.case, "job_id": env.job, "finding_id": None}


def test_preserved_evidence_shows_its_hash_and_excerpt(env):
    keep_finding(env)
    rid = ask(env).json()["request_id"]
    assert authorize(env, rid).status_code == 200
    ev = {x["ref"]["raw_locator"]: x for x in draft(env).json()["model"]["findings"][0]["evidence"]}
    assert ev["row:2"]["state"] == "preserved" and ev["row:2"]["intact"] is True
    assert len(ev["row:2"]["sha256"]) == 64 and ev["row:2"]["excerpt"]["resource"] == f"{TOKEN}-1"
    assert ev["row:3"]["state"] == "live"
    with env.db.transaction() as conn:  # the run's data expires: unpreserved references become unresolved
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    ev = {x["ref"]["raw_locator"]: x for x in draft(env).json()["model"]["findings"][0]["evidence"]}
    assert (ev["row:2"]["state"], ev["row:3"]["state"], ev["row:3"]["reason"]) == (
        "preserved", "unresolved", "run_data_expired")
    t = draft(env).json()["model"]["totals"]
    assert (t["evidence_preserved"], t["evidence_unresolved"], t["evidence_live"]) == (1, 1, 0)


# Escaping --------------------------------------------------------------------------------------------------------

def rendered(e, fmt, **params) -> str:
    r = e.c.get(f"{API}/cases/{e.case}/report/render", params={"format": fmt, **params}, headers=e.h["user-a"])
    assert r.status_code == 200, r.text
    assert r.headers["x-content-type-options"] == "nosniff" and "attachment" in r.headers["content-disposition"]
    assert r.headers["x-report-sha256"] == hashlib.sha256(r.content).hexdigest()
    return r.text


def test_renderings_escape_content_and_prevent_formula_execution(env):
    populated(env)
    html = rendered(env, "html")
    low = html.lower()
    assert "<script" not in low and "<iframe" not in low and "<img" not in low and "<b>" not in low
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "&lt;iframe src=x&gt;" in html
    assert "<a " not in low and "href" not in low and "src=" not in low.replace("src=x", "")
    assert "default-src 'none'" in html and "script-src 'none'" in html and "http-equiv=\"Content-Security-Policy\"" in html
    r = env.c.get(f"{API}/cases/{env.case}/report/render", params={"format": "html"}, headers=env.h["user-a"])
    assert "default-src 'none'" in r.headers["content-security-policy"]

    md = rendered(env, "md")
    assert "<script>" not in md and "<iframe" not in md and "](javascript" not in md
    assert r"\[c\]\(javascript\:alert\(2\)\)" in md and "&lt;script&gt;" in md
    assert "\n# not a heading" not in md and r"\# not a heading" in md

    rows = list(csv.reader(io.StringIO(rendered(env, "csv"))))
    cells = [c for row in rows for c in row]
    assert not [c for c in cells if c.lstrip(" ").startswith(("=", "+", "-", "@", "\t", "\r"))]
    assert "'" + EVIL in cells and "'" + NOTE in cells and "'" + RECO.strip() in cells
    assert rows[0] == ["section", "item", "field", "value"] and rows[1][0] == "draft"


# Redaction and scope -------------------------------------------------------------------------------------------

def test_redacted_exports_never_reveal_excluded_values(env):
    keep_finding(env, reason="reason-zq for subj-a at row:3 by user-a")
    rid = ask(env).json()["request_id"]
    assert authorize(env, rid).status_code == 200
    env.c.post(f"{API}/cases/{env.case}/notes", json={"text": NOTE}, headers=env.h["user-a"])
    alert(env)
    excluded = ["subj-a", "row:2", "row:3", "eid-1", f"{TOKEN}-1", "note-zq", "user-a", env.a]
    forms = [*excluded, *(md_escape(v) for v in excluded)]  # Markdown escapes punctuation
    full = rendered(env, "md")
    assert all(md_escape(v) in full for v in ("subj-a", "row:2", f"{TOKEN}-1", "note-zq", "user-a"))
    for fmt in ("md", "html", "csv"):
        out = rendered(env, fmt, profile="external")
        assert [v for v in forms if v in out] == [], fmt
        assert all(md_escape(x) in out if fmt == "md" else x in out for x in ("[subject 1]", "[locator removed]"))
    model = draft(env, profile="external").json()
    assert [v for v in excluded if v in json.dumps(model["model"])] == []
    assert model["model"]["redaction"] == {"profile": "external",
                                           "exclude": ["subjects", "locators", "excerpts", "notes", "user_names"]}
    assert model["model"]["totals"]["notes"] == 0
    pseudo = rendered(env, "csv", profile="pseudonymized")
    assert "subj-a" not in pseudo and "row:2" in pseudo
    custom = rendered(env, "csv", exclude=["excerpts"])
    assert f"{TOKEN}-1" not in custom and "subj-a" in custom
    assert draft(env, profile="nope").json()["code"] == "profile_unknown"


def test_non_members_and_other_cases_stay_hidden(env):
    keep_finding(env)
    for path in ("report", "report/render?format=md", "reports"):
        r = env.c.get(f"{API}/cases/{env.case}/{path}", headers=env.h["user-b"])
        assert r.status_code == 404 and r.json()["code"] == "not_found", path
    assert sign(env, "0" * 64, user="user-b").status_code == 404
    r = env.c.put(f"{API}/cases/{env.case}/report/recommendations", json={"text": "t"}, headers=env.h["user-b"])
    assert r.status_code == 404
    other_job = queued_job(env.db, "run-z")  # a run of another case user-a belongs to
    assert draft(env, job_id=other_job).status_code == 404
    with env.db.transaction() as conn:  # a selection copied from a case user-a is not a member of
        hidden = create_case(conn, "hidden-title-zq", owner_id=env.b)
        record = {"method": "existing_case", "origin": "analyst", "raw_count": 1, "unique_count": 1,
                  "duplicates_removed": 0, "exclusions": [], "subject_ids": ["subj-a"], "source_case_id": hidden,
                  "source_scope_ids": ["scope-zq"]}
        conn.execute("INSERT INTO selections (id, case_id, method, origin, record_json, job_id, created_at) "
                     "VALUES ('sel-1', ?, 'existing_case', 'analyst', ?, ?, ?)",
                     (env.case, json.dumps(record), env.job, ts(_now())))
    r = draft(env)
    s = r.json()["model"]["runs"][0]["selection"]
    assert s["recorded"] is True and s["method"] == "existing_case" and s["source_case"] is None
    assert hidden not in r.text and "hidden-title-zq" not in r.text and "scope-zq" not in r.text
    assert other_job not in r.text
    for fmt in ("md", "html", "csv"):
        out = rendered(env, fmt)
        assert hidden not in out and md_escape(hidden) not in out


# Sign-off, versions and exports ------------------------------------------------------------------------------

def test_sign_off_creates_an_immutable_hashed_version(env):
    populated(env)
    d = draft(env).json()
    assert sign(env, "f" * 64).json()["code"] == "report_changed"
    r = sign(env, d["content_sha256"])
    assert r.status_code == 201, r.json()
    v = r.json()
    assert v["version"] == 1 and v["signed_by"] == "user-a" and v["integrity"]["intact"] is True
    assert v["model"]["sign_off"]["statement"] == "statement-1" and v["content_sha256"] == d["content_sha256"]
    with env.db.transaction() as conn:
        row = conn.execute("SELECT * FROM report_versions WHERE id = ?", (v["version_id"],)).fetchone()
        assert hashlib.sha256(row["model_json"].encode()).hexdigest() == row["model_sha256"] == v["model_sha256"]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE report_versions SET statement = 'x' WHERE id = ?", (v["version_id"],))
    # The stored renderings are reproducible: an unredacted export has exactly the signed rendering hash.
    for fmt in ("md", "html", "csv"):
        e = export(env, v["version_id"], fmt)
        assert e.status_code == 201 and e.json()["sha256"] == v["rendered_sha256"][fmt], fmt
    env.c.post(f"{API}/cases/{env.case}/notes", json={"text": "note-2"}, headers=env.h["user-a"])
    assert sign(env, d["content_sha256"]).json()["code"] == "report_changed"  # the report changed meanwhile
    v2 = sign(env, draft(env).json()["content_sha256"]).json()
    assert v2["version"] == 2
    listed = env.c.get(f"{API}/cases/{env.case}/reports", headers=env.h["user-a"]).json()
    assert [x["version"] for x in listed] == [1, 2]
    one = env.c.get(f"{API}/reports/{v['version_id']}", headers=env.h["user-a"]).json()
    assert one["model_sha256"] == v["model_sha256"] and one["model"]["totals"]["notes"] == 1  # unchanged
    assert env.c.get(f"{API}/reports/{v['version_id']}", headers=env.h["user-b"]).status_code == 404


def test_stored_totals_mismatch_is_detected_and_blocks_export(env):
    populated(env)
    vid = sign(env, draft(env).json()["content_sha256"]).json()["version_id"]
    with env.db.transaction() as conn:
        row = conn.execute("SELECT * FROM report_versions WHERE id = ?", (vid,)).fetchone()
        model = json.loads(row["model_json"])
        model["totals"]["findings"] = 7  # an invented count, with a matching hash so only the totals check fails
        text = json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        conn.execute("DROP TRIGGER report_versions_immutable")
        conn.execute("UPDATE report_versions SET model_json = ?, model_sha256 = ? WHERE id = ?",
                     (text, hashlib.sha256(text.encode()).hexdigest(), vid))
    v = env.c.get(f"{API}/reports/{vid}", headers=env.h["user-a"]).json()
    assert v["integrity"] == {"model_sha256_ok": True, "totals_ok": False, "intact": False} and v["model"] is None
    r = export(env, vid, "md")
    assert (r.status_code, r.json()["code"]) == (409, "integrity_failed")


def test_export_download_rechecks_access_and_hash(env):
    populated(env)
    vid = sign(env, draft(env).json()["content_sha256"]).json()["version_id"]
    assert env.c.post(f"{API}/cases/{env.case}/members", json={"user_id": env.b},
                      headers=env.h["user-a"]).status_code == 201
    e = export(env, vid, "csv", profile="external").json()
    assert e["download"] == f"/api/v1/exports/{e['export_id']}"
    r = env.c.get(f"{API}/exports/{e['export_id']}", headers=env.h["user-b"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert hashlib.sha256(r.content).hexdigest() == e["sha256"] == r.headers["x-report-sha256"]
    assert "subj-a" not in r.text and "user-a" not in r.text
    html = export(env, vid, "html").json()
    h = env.c.get(f"{API}/exports/{html['export_id']}", headers=env.h["user-b"])
    assert "default-src 'none'" in h.headers["content-security-policy"]
    listed = env.c.get(f"{API}/cases/{env.case}/exports", headers=env.h["user-b"]).json()
    assert {x["export_id"] for x in listed} == {e["export_id"], html["export_id"]}

    assert env.c.delete(f"{API}/cases/{env.case}/members/{env.b}", headers=env.h["user-a"]).status_code == 200
    for path in (f"/exports/{e['export_id']}", f"/reports/{vid}", f"/cases/{env.case}/exports"):
        r = env.c.get(f"{API}{path}", headers=env.h["user-b"])
        assert (r.status_code, r.json()["code"]) == (404, "not_found"), path
    assert export(env, vid, "md", user="user-b").status_code == 404

    with env.db.transaction() as conn:
        conn.execute("UPDATE exports SET sha256 = ? WHERE id = ?", ("0" * 64, e["export_id"]))
    r = env.c.get(f"{API}/exports/{e['export_id']}", headers=env.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (409, "integrity_failed")
    with env.db.transaction() as conn:
        actions = {tuple(x) for x in conn.execute("SELECT action, outcome FROM audit WHERE action LIKE 'export.%'")}
    assert {("export.download", "granted"), ("export.download", "denied"),
            ("export.download", "integrity_failed")} <= actions


def test_alert_reviewers_and_approvers_cannot_build_reports(env):
    with env.db.transaction() as conn:
        approver = uid(env, "approver-1")
        token = create_session(conn, approver, timedelta(hours=1))
    r = env.c.get(f"{API}/cases/{env.case}/report", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403


# Formats and briefings (17C) ---------------------------------------------------------------------------------

def test_formats_list_availability_and_a_missing_renderer_hides_its_format(env, monkeypatch):
    r = env.c.get(f"{API}/report-formats", headers=env.h["user-a"])
    assert r.status_code == 200 and [x["format"] for x in r.json() if x["available"]] == list(rf.FORMATS)
    populated(env)
    vid = sign(env, draft(env).json()["content_sha256"]).json()["version_id"]
    docx = export(env, vid, "docx").json()  # recorded while its renderer worked

    for fmt in ("pdf", "docx"):
        monkeypatch.setitem(rf.RENDERERS, fmt, replace(rf.RENDERERS[fmt], probe=lambda: "font_missing"))
    rf.probe_cache_clear()
    listed = {x["format"]: x for x in env.c.get(f"{API}/report-formats", headers=env.h["user-a"]).json()}
    assert (listed["pdf"]["available"], listed["pdf"]["reason"]) == (False, "font_missing")
    assert listed["xlsx"]["available"] is True
    for r in (draft(env, format="pdf"), rendered_response(env, "pdf"), export(env, vid, "pdf"),
              export(env, vid, "pdf", briefing=True)):
        assert (r.status_code, r.json()["code"]) == (422, "renderer_unavailable"), r.json()
    v2 = sign(env, draft(env).json()["content_sha256"]).json()
    assert not {"pdf", "briefing:pdf", "docx", "briefing:docx"} & set(v2["rendered_sha256"])
    assert {"md", "briefing:md", "xlsx", "briefing:xlsx", "json"} <= set(v2["rendered_sha256"])
    r = env.c.get(f"{API}/exports/{docx['export_id']}", headers=env.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (410, "renderer_unavailable")
    monkeypatch.undo()
    rf.probe_cache_clear()
    assert env.c.get(f"{API}/exports/{docx['export_id']}", headers=env.h["user-a"]).status_code == 200


def rendered_response(e, fmt, **params):
    return e.c.get(f"{API}/cases/{e.case}/report/render", params={"format": fmt, **params}, headers=e.h["user-a"])


def test_every_enabled_format_and_briefing_exports_and_verifies(env):
    populated(env)
    v = sign(env, draft(env).json()["content_sha256"]).json()
    keys = {rf.key(f, b) for f in rf.FORMATS for b in (False, True)}
    assert set(v["rendered_sha256"]) == keys
    made = []
    for fmt in rf.FORMATS:
        for briefing in (False, True):
            e = export(env, v["version_id"], fmt, briefing=briefing)
            assert e.status_code == 201, e.json()
            assert e.json()["sha256"] == v["rendered_sha256"][rf.key(fmt, briefing)]  # same bytes as signed
            assert (e.json()["format"], e.json()["briefing"]) == (fmt, briefing)
            red = export(env, v["version_id"], fmt, briefing=briefing, profile="external").json()
            r = env.c.get(f"{API}/exports/{red['export_id']}", headers=env.h["user-a"])
            assert r.status_code == 200 and hashlib.sha256(r.content).hexdigest() == red["sha256"]
            assert r.headers["content-type"].split(";")[0] == rf.RENDERERS[fmt].content_type.split(";")[0]
            kind = "briefing" if briefing else "report"
            assert f'filename="{kind}-{env.case}-v1-' in r.headers["content-disposition"]
            # Zip parts are stored, PDF text is ASCII: excluded values would show in the raw bytes.
            assert [x for x in (b"subj-a", b"user-a", b"note-zq") if x in r.content] == [], (fmt, briefing)
            made += [e.json(), red]
    listed = env.c.get(f"{API}/cases/{env.case}/exports", headers=env.h["user-a"]).json()
    assert {(x["export_id"], x["format"], x["briefing"]) for x in listed} == {
        (x["export_id"], x["format"], x["briefing"]) for x in made}


def test_drafts_preview_text_formats_and_download_binary_ones(env):
    fid = populated(env)
    j = draft(env, format="json").json()
    body = json.loads(j["rendered"])
    assert (body["schema"], body["draft"], body["report"]["case"]["case_id"]) == ("argus.report/1", True, env.case)
    p = draft(env, format="pdf").json()
    assert (p["format"], p["rendered"], p["briefing"]) == ("pdf", None, False)
    b = draft(env, format="md", briefing="true").json()
    assert b["briefing"] is True and b["rendered"].startswith("# Briefing\\: ")
    r = rendered_response(env, "pdf", briefing="true")
    assert r.status_code == 200 and r.content.startswith(b"%PDF-1.4")
    assert f'filename="briefing-draft-{env.case}.pdf"' in r.headers["content-disposition"]
    scoped = json.loads(draft(env, finding_id=fid, format="json", briefing="true").json()["rendered"])["briefing"]
    assert scoped["scope"]["kind"] == "finding" and [f["finding_id"] for f in scoped["findings"]] == [fid]
    assert scoped["summary"]["findings"] == 1 and scoped["coverage_limits"]


def test_concurrent_sign_offs_get_distinct_versions(env, monkeypatch):
    """Sentinel L2: the version number is computed under the write lock; a second sign-off racing the first gets
    the next number instead of a duplicate (the NULL job/finding columns made the old UNIQUE ineffective)."""
    import threading
    import time
    populated(env)
    sha = draft(env).json()["content_sha256"]
    real, numbered, go, out = rf.signed_hashes, threading.Event(), threading.Event(), {}

    def paused(m):  # runs after the version number was chosen
        if not numbered.is_set():
            numbered.set()
            assert go.wait(10)
            time.sleep(0.2)
        return real(m)

    monkeypatch.setattr(rf, "signed_hashes", paused)

    def a():
        out["a"] = sign(env, sha)

    def b():
        assert numbered.wait(10)
        go.set()
        out["b"] = sign(env, sha, statement="statement-2")

    threads = [threading.Thread(target=a), threading.Thread(target=b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert (out["a"].status_code, out["b"].status_code) == (201, 201), (out["a"].json(), out["b"].json())
    assert sorted((out["a"].json()["version"], out["b"].json()["version"])) == [1, 2]


def test_case_scope_versions_are_unique_despite_null_scope_columns(env):
    populated(env)
    v = sign(env, draft(env).json()["content_sha256"]).json()
    with env.db.transaction() as conn, pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("INSERT INTO report_versions (id, case_id, scope_kind, version, model_json, model_sha256, "
                     "content_sha256, rendered_json, signed_by, signed_at, statement) SELECT 'rpt-dup', case_id, "
                     "scope_kind, version, model_json, model_sha256, content_sha256, rendered_json, signed_by, "
                     "signed_at, statement FROM report_versions WHERE id = ?", (v["version_id"],))
