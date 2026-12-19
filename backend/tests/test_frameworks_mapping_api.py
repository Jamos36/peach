"""13B API: suggestions from facts rebuilt per request (finding basis, stored AI governance review, records re-read
live), model candidates post-validated (scripted FunctionModel), abstention and policy guards, frameworks missing,
analyst decisions as finding versions with the snapshot version and sha256. Structural fixtures only: opaque
tokens, a handful of inline rows in a tmp export, public framework IDs."""

import base64
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from _frameworks_support import catalog, rule
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from argus.aigov import AIEvidence, AIReview, EvidenceProvenance, ModelRef, ReviewCounts
from argus.analytics import Feature, Label
from argus.api.aigov_routes import StoredReview
from argus.api.frameworks_routes import MappingConfig
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.commands import CommandConfig, ReviewConfig
from argus.contracts import Disposition, EventRef, Finding, Interval
from argus.db import SourceConfig, save_source, ts
from argus.discovery import findings as store
from argus.discovery.candidates import (
    Candidate,
    Corroboration,
    CoverageQuality,
    Magnitude,
    Persistence,
    Signal,
)
from argus.inference.config import ModelProvider
from argus.inference.service import Inference, Limits, RouteModel
from argus.registry import ModuleStatus
from argus.settings import Settings

API = "/api/v1"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
ENC = "powershell.exe -NoProfile -EncodedCommand " + base64.b64encode("tok-1 tok-2".encode("utf-16-le")).decode()
ROWS = [  # ts, image, command line, action
    ("2026-01-01T09:00:00+00:00", "cmd.exe", "cmd.exe /c echo tok-1 | more", "act-1"),
    ("2026-01-01T10:00:00+00:00", "powershell.exe", ENC, ""),
    ("2026-01-01T11:00:00+00:00", "", "", ""),
]
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"source_event_id": "eid", "process.name": "img",
                                                    "process.command_line": "cmd", "action": "act"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 20_000, "max_rows": 100, "max_record_bytes": 2000, "max_field_chars": 1000,
               "max_fields": 10, "max_page_size": 50},
}
PARSE = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                      max_parent_age=timedelta(days=1), long_command_chars=1000, min_base64_chars=16,
                      min_obfuscation_hits=2)
LIMITS = Limits(requests=3, output_retries=1, tool_calls=0, total_tokens=None, timeout_seconds=10)


class Script:
    def __init__(self, *outputs):
        self.outputs, self.seen = list(outputs), []

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        self.seen.append(repr(messages))
        out = self.outputs[min(len(self.seen) - 1, len(self.outputs) - 1)]
        return ModelResponse(parts=[ToolCallPart(tool_name="final_result", args=out)])


class ScriptedInference(Inference):
    def __init__(self, script: Script, classes=("metadata", "event_fields", "command_text")):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments={"detection.mapping": "m-1"}, allowed_data_classes=classes)
        super().__init__(Settings(), [provider])
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


def _candidate(job: str) -> Candidate:
    sig = Signal(day=date(2026, 1, 1), source_id="src-1", feature=Feature.events, label=Label.scored)
    return Candidate(candidate_id="cand-1", job_id=job, rank=1, subject_ref="subj-a",
                     period=Interval(start=T0, end=T0 + DAY), basis="single_source", isolated=True,
                     magnitude=Magnitude(robust_z=None, z_signal=None, abs_signal=None),
                     persistence=Persistence(deviating_days=1, span_days=1, longest_run_days=1),
                     corroboration=Corroboration(independent_sources=1, lineages=(), sources=("src-1",),
                                                 features=("events",), change_points=0),
                     coverage=CoverageQuality(state="complete", gap_days=()), signals=(sig,))


@pytest.fixture
def env(tmp_path):
    export = tmp_path / "exports" / "export.csv"
    export.parent.mkdir()
    export.write_text("ts,subj,img,cmd,act,eid\n" + "".join(
        f'{t},subj-a,{img},"{cmd}",{act},ev-{i}\n' for i, (t, img, cmd, act) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", frameworks_dir=tmp_path / "fw" / "frameworks",
                 worker_in_process=False,
                 enabled_modules=frozenset({"file_export", "analytics", "commands", "inference", "frameworks"}),
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    app.state.commands_config = ReviewConfig(parse=PARSE, max_scan_events=100, scan_page_size=50)
    app.state.mapping_config = MappingConfig(max_records=5, model=LIMITS)
    e = type("Env", (), {"uid": None})()
    e.script = Script({"abstain": True, "candidates": []})
    app.state.inference_factory = lambda conn, settings: ScriptedInference(e.script)
    tokens = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            e.uid = uid if name == "user-a" else e.uid
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(export), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e.c, e.app, e.h = c, app, tokens
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    iv = {"start": T0.isoformat(), "end": (T0 + 3 * DAY).isoformat()}
    r = c.post(f"{API}/cases/{e.case}/scopes", headers=tokens["user-a"], json={
        "subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv, "purpose": "purpose-a",
        "valid_until": (datetime.now(UTC) + DAY).isoformat()})
    scope = r.json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{scope}/approve", headers=tokens["approver-1"]).status_code == 200
    r = c.post(f"{API}/investigations/launch", headers={**tokens["user-a"], "Idempotency-Key": "key-1"}, json={
        "case_id": e.case, "scope_id": scope, "subject_id": "subj-a", "source_id": "src-1", "reason": "reason-a",
        "interval": iv, "budgets": {}, "test": True})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    e.cat = catalog(tmp_path / "fw")
    return e


def finding(e, fid: str, *events: int) -> str:
    refs = tuple(EventRef(source_id="src-1", source_event_id=f"ev-{i}", raw_locator=f"row:{i + 1}") for i in events)
    f = Finding(finding_id=fid, version=1, run_id="run-1", subject_ref="subj-a", period=Interval(start=T0, end=T0 + DAY),
                event_refs=refs, uncertainty="unc-1", disposition=Disposition(reason="r-1"))
    with e.app.state.db.transaction() as conn:
        store.insert(conn, e.case, e.job, store.FindingBody(finding=f, candidate_id="cand-1", basis=_candidate(e.job),
                                                            review_state="not_requested", request_hash="h-1"), e.uid)
    return fid


def aigov(e, *states: str):
    ev = tuple(AIEvidence(state=s, subject_id="subj-a", identity_kind="user", resolution_status="resolved",
                          model=ModelRef(catalog_id="cat-1"), match_basis="name", match_strength="strong",
                          first_seen=T0, last_seen=T0, provenance=EvidenceProvenance()) for s in states)
    rv = AIReview(interval=Interval(start=T0, end=T0 + 3 * DAY), catalog_version="v-1", observation_mapping="om-1",
                  evidence=ev, summaries=(), counts=ReviewCounts(rows_in_scope=0, classified_rows=0,
                                                                  unclassified_rows=0, unresolved_rows=0))
    with e.app.state.db.transaction() as conn:
        conn.execute("INSERT INTO aigov_reviews (job_id, record_json, computed_by, computed_at) VALUES (?, ?, ?, ?)",
                     (e.job, StoredReview(review=rv, references=(), reads=(), config_version="v-1").model_dump_json(),
                      e.uid, ts(T0)))


def explain(e, kind="approved_local_development"):
    with e.app.state.db.transaction() as conn:
        conn.execute("INSERT INTO aigov_explanations (id, case_id, job_id, subject_id, model_key, model_json, kind, "
                     "reference, author, created_at) VALUES ('aix-1', ?, ?, 'subj-a', 'cat:cat-1', ?, ?, 'ref-1', ?, ?)",
                     (e.case, e.job, ModelRef(catalog_id="cat-1").model_dump_json(), kind, e.uid, ts(T0)))


def suggest(e, fid, user="user-a", **params):
    return e.c.post(f"{API}/findings/{fid}/mappings/suggest", params=params, headers=e.h[user])


def decide(e, fid, base, *decisions, user="user-a"):
    return e.c.post(f"{API}/findings/{fid}/mappings/decide", json={"base_version": base, "decisions": decisions},
                    headers=e.h[user])


def test_rule_suggestion_from_live_record_facts_with_contrary_fact(env):
    env.cat.put_local_mapping(rule("lm-1", "attack", "T1059", all_of=("command.operator=|",),
                                   any_of=("event.action=*",), contrary=("aigov.explanation=*",)))
    explain(env)
    fid = finding(env, "fnd-1", 0)
    r = suggest(env, fid)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "suggested" and body["model"]["state"] == "not_requested", body["missing"]
    s = body["suggestions"]
    assert [(x["framework"], x["external_id"], x["source"], x["rule_id"]) for x in s] == [
        ("attack", "T1059", "rule", "lm-1")]
    assert s[0]["matched_facts"] == ["command.operator=|", "event.action=act-1"]
    assert s[0]["contrary_facts"] == ["aigov.explanation=approved_local_development"]
    assert s[0]["snapshot"] == env.cat.active("attack").model_dump()
    facts = {f["fact_id"] for f in body["facts"]}
    assert {"signal=events", "source=src-1", "command.family=cmd", "event.action=act-1"} <= facts
    assert body["catalogs"]["atlas"]["version"] == "4.9.0"


def test_model_candidates_invented_revoked_and_unsupported_are_rejected(env):
    env.script = Script({"abstain": False, "candidates": [
        {"framework": "attack", "external_id": "T1059", "matched_facts": ["command.operator=|"], "rationale": "h-1"},
        {"framework": "attack", "external_id": "T7777", "matched_facts": ["command.operator=|"]},
        {"framework": "attack", "external_id": "T1086", "matched_facts": ["command.operator=|"]},
        {"framework": "attack", "external_id": "TA0002", "matched_facts": ["command.operator=|"]},
        {"framework": "atlas", "external_id": "AML.T0010", "matched_facts": ["event.action=act-invented"]}]})
    r = suggest(env, finding(env, "fnd-1", 0), model="true").json()
    assert r["model"]["state"] == "complete" and r["model"]["provenance"]["model"] == "m-1"
    assert [(x["external_id"], x["source"]) for x in r["suggestions"]] == [("T1059", "model")]
    assert [(x["external_id"], x["reason"]) for x in r["rejected"]] == [
        ("T7777", "unknown_id"), ("T1086", "revoked"), ("TA0002", "unsupported_classification"),
        ("AML.T0010", "invented_fact")]
    sent = env.script.seen[0]
    assert "command.operator=|" in sent and "tok-1" not in sent  # fact ids only, never record text


def test_model_classification_field_is_refused_not_stored(env):
    env.script = Script({"abstain": False, "verdict": "malicious", "candidates": []})
    r = suggest(env, finding(env, "fnd-1", 0), model="true").json()
    assert r["model"]["state"] == "failed" and r["suggestions"] == []


def test_model_abstention_is_valid(env):
    r = suggest(env, finding(env, "fnd-1", 0), model="true").json()
    assert r["state"] == "abstained" and r["model"]["state"] == "abstained"
    assert r["reasons"] == ["no_rule_matched", "model_abstained"]


def test_encoding_only_record_abstains_without_calling_the_model(env):
    env.cat.put_local_mapping(rule("lm-1", "attack", "T1059.001", any_of=("command.flag=*", "command.ref=*")))
    r = suggest(env, finding(env, "fnd-1", 1), model="true").json()
    assert "command.flag=encoded_command" in {f["fact_id"] for f in r["facts"]}
    assert r["state"] == "abstained" and r["reasons"] == ["encoding_only"]
    assert r["model"] == {"state": "skipped", "reason": "encoding_only", "provenance": None}
    assert env.script.seen == []


def test_local_model_download_alone_gets_no_label(env):
    aigov(env, "transferred", "present")
    env.cat.put_local_mapping(rule("lm-1", "atlas", "AML.T0010", any_of=("aigov.state=*",)))
    r = suggest(env, finding(env, "fnd-1", 2), model="true").json()
    assert {"aigov.state=transferred", "aigov.state=present"} <= {f["fact_id"] for f in r["facts"]}
    assert r["state"] == "abstained" and r["reasons"] == ["download_or_presence_only"]
    assert r["suggestions"] == [] and env.script.seen == []


def test_frameworks_not_imported_is_unavailable(env, tmp_path):
    from argus.frameworks import FrameworkCatalog
    env.app.state.framework_catalog = FrameworkCatalog(tmp_path / "empty")
    r = suggest(env, finding(env, "fnd-1", 0), model="true").json()
    assert r["state"] == "unavailable" and r["reasons"] == ["frameworks_not_imported"]
    assert r["catalogs"] == {"attack": None, "atlas": None} and env.script.seen == []
    assert decide(env, "fnd-1", 1, {"framework": "attack", "external_id": "T1059", "decision": "accepted",
                                    "source": "analyst", "matched_facts": ["command.operator=|"]}
                  ).json()["code"] == "frameworks_not_imported"


def test_analyst_decision_creates_a_finding_version_with_snapshot(env):
    fid = finding(env, "fnd-1", 0)
    snap = env.cat.active("attack")
    r = decide(env, fid, 1,
               {"framework": "attack", "external_id": "T1059", "decision": "accepted", "source": "model",
                "matched_facts": ["command.operator=|", "event.action=act-1"], "note": "n-1"},
               {"framework": "atlas", "external_id": "AML.T0011", "decision": "rejected", "source": "model"})
    assert r.status_code == 201, r.json()
    f = r.json()
    assert f["finding"]["version"] == 2 and f["latest_version"] == 2
    m = f["finding"]["framework_mappings"]
    assert [(x["framework"], x["technique_id"], x["analyst_decision"]) for x in m] == [
        ("attack", "T1059", "accepted"), ("atlas", "AML.T0011", "rejected")]
    assert (m[0]["catalog_version"], m[0]["catalog_sha256"]) == (snap.version, snap.sha256)
    assert m[0]["decided_by"] == "user-a" and m[0]["matched_facts"] == ["command.operator=|", "event.action=act-1"]
    assert m[1]["catalog_version"] == "4.9.0"
    g = env.c.get(f"{API}/findings/{fid}/mappings", headers=env.h["user-a"]).json()
    assert g["version"] == 2 and [row["snapshot_active"] for row in g["mappings"]] == [True, True]
    assert env.c.get(f"{API}/findings/{fid}/mappings", params={"version": 1},
                     headers=env.h["user-a"]).json()["mappings"] == []
    # earlier version remains; stale base is a conflict
    assert decide(env, fid, 1, {"framework": "attack", "external_id": "T1059", "decision": "rejected",
                                "source": "model"}).status_code == 409


@pytest.mark.parametrize("bad, reason", [
    ({"external_id": "T7777", "matched_facts": ["command.operator=|"]}, "unknown_id"),
    ({"external_id": "T1086", "matched_facts": ["command.operator=|"]}, "revoked"),
    ({"external_id": "T1059", "matched_facts": ["command.operator=&&"]}, "invented_fact"),
])
def test_decisions_with_invented_ids_or_facts_are_refused(env, bad, reason):
    fid = finding(env, "fnd-1", 0)
    r = decide(env, fid, 1, {"framework": "attack", "decision": "accepted", "source": "analyst", **bad})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == reason
    assert env.c.get(f"{API}/findings/{fid}", headers=env.h["user-a"]).json()["latest_version"] == 1


def test_gates_config_module_and_case_membership(env):
    fid = finding(env, "fnd-1", 0)
    assert suggest(env, fid, user="user-b").status_code == 404
    env.app.state.mapping_config = None
    assert suggest(env, fid).json()["reasons"] == ["config_unset"]
    env.app.state.mapping_config = MappingConfig(max_records=5)
    states = env.app.state.registry.states
    states["frameworks"] = states["frameworks"].model_copy(update={"status": ModuleStatus.disabled})
    assert suggest(env, fid).status_code == 424


def test_command_facts_need_a_route_approved_for_command_text(env):
    """M6: a finding with command facts declares command_text; a route without it is refused before any I/O."""
    env.app.state.inference_factory = lambda conn, settings: ScriptedInference(env.script,
                                                                              classes=("metadata", "event_fields"))
    r = suggest(env, finding(env, "fnd-1", 0), model="true").json()
    assert any(f["fact_id"].startswith("command.") for f in r["facts"])
    assert r["model"]["state"] != "abstained" and "data_class_not_allowed" in str(r["model"])
    assert env.script.seen == []
