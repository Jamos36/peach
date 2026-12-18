"""13C coverage matrix: six dimensions per technique reported separately (knowledge, data availability, rule
implementation, validation, observation, analyst confirmation); a framework import adds knowledge only; a
disconnected or disabled source changes availability only; observation is scoped to the reader's cases.
Structural fixtures only: opaque tokens, public framework IDs, a handful of inline rows."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from _frameworks_support import VERSIONS, bundle, catalog, rule
from fastapi.testclient import TestClient
from test_frameworks_mapping_api import API, DAY, DEFINITION, ROWS, T0, _candidate

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import Disposition, EventRef, Finding, FrameworkMapping, Interval, ModelProvenance
from argus.db import SourceConfig, save_source
from argus.db.source_status import record_contact
from argus.discovery import findings as store
from argus.frameworks.matrix import CoverageConfig, TechniqueRequirement
from argus.inference.service import Limits
from argus.registry import ModuleStatus
from argus.rules import RuleDefinition, content_hash
from argus.rules.proposal import propose
from argus.rules.replay import Forecast, JobReplay, ReplayResult
from argus.rules.replay import save as save_replay
from argus.settings import Settings

COVERAGE = CoverageConfig(
    source_observations={"src-1": ("process_launch",), "src-gone": ("network_flow",)},
    techniques=(TechniqueRequirement(framework="attack", external_id="T1059", any_of=("process_launch",)),
                TechniqueRequirement(framework="attack", external_id="T1105", any_of=("network_flow",)),
                TechniqueRequirement(framework="attack", external_id="T1200", any_of=("device_event",))))


def definition(*techniques: str) -> dict:
    return {"name": "rule-1", "dedup_by": ["subject", "day"], "cooldown_days": 0, "severity_hint": "low",
            "condition": {"type": "fact", "kind": "deviation",
                          "where": [{"field": "robust_z", "op": "abs_gte", "value": 3}]},
            "techniques": [{"framework": "attack", "external_id": t} for t in techniques]}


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
                 enabled_modules=frozenset({"file_export", "analytics", "frameworks", "rules"}),
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    app.state.coverage_config = COVERAGE
    e = type("Env", (), {})()
    tokens, uids = {}, {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uids[name] = create_user(conn, name, "testpass0001", roles)
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uids[name], timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(export), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e.c, e.app, e.h, e.uids = c, app, tokens, uids
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    iv = {"start": T0.isoformat(), "end": (T0 + 3 * DAY).isoformat()}
    scope = c.post(f"{API}/cases/{e.case}/scopes", headers=tokens["user-a"], json={
        "subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv, "purpose": "purpose-a",
        "valid_until": (datetime.now(UTC) + DAY).isoformat()}).json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{scope}/approve", headers=tokens["approver-1"]).status_code == 200
    r = c.post(f"{API}/investigations/launch", headers={**tokens["user-a"], "Idempotency-Key": "key-1"}, json={
        "case_id": e.case, "scope_id": scope, "subject_id": "subj-a", "source_id": "src-1", "reason": "reason-a",
        "interval": iv, "budgets": {}, "test": True})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    e.cat = catalog(tmp_path / "fw")
    e.tmp = tmp_path
    return e


def add_finding(e, fid: str, *mappings: tuple[str, str]) -> None:
    snap = e.cat.active("attack")
    maps = tuple(FrameworkMapping(framework="attack", technique_id=t, catalog_version=snap.version,
                                  catalog_sha256=snap.sha256, analyst_decision=d, source="analyst",
                                  decided_by="user-a", decided_at=T0) for t, d in mappings)
    f = Finding(finding_id=fid, version=1, run_id="run-1", subject_ref="subj-a", period=Interval(start=T0, end=T0 + DAY),
                event_refs=(EventRef(source_id="src-1", source_event_id="ev-0", raw_locator="row:1"),),
                uncertainty="unc-1", disposition=Disposition(reason="r-1"), framework_mappings=maps)
    with e.app.state.db.transaction() as conn:
        store.insert(conn, e.case, e.job, store.FindingBody(finding=f, candidate_id="cand-1", basis=_candidate(e.job),
                                                            review_state="not_requested", request_hash="h-1"),
                     e.uids["user-a"])


def shadow_rule(e, *techniques: str) -> tuple[str, int]:
    r = e.c.post(f"{API}/rules", json=definition(*techniques), headers=e.h["user-a"]).json()
    rid, rev = r["rule_id"], r["revision"]
    assert e.c.post(f"{API}/rules/{rid}/revisions/{rev}/propose", headers=e.h["user-a"]).status_code == 200
    assert e.c.post(f"{API}/rules/{rid}/revisions/{rev}/approve", headers=e.h["approver-1"],
                    json={"level": "shadow", "revision_hash": r["content_hash"]}).status_code == 200
    return rid, rev


def validate(e, rid: str, rev: int, h: str, evaluated: bool) -> str:
    result = ReplayResult(rule_id=rid, revision=rev, revision_hash=h, judgment="none",
                          jobs=(JobReplay(job_id=e.job, state="evaluated" if evaluated else "inputs_unavailable",
                                          examined_days=2 if evaluated else 0),),
                          days=(), matches=0, would_alert=0, duplicates=0, cooled=0,
                          forecast=Forecast(state="insufficient_coverage", examined_days=2, min_days=5))
    with e.app.state.db.transaction() as conn:
        replay_id = save_replay(conn, e.uids["user-a"], result, [e.job])
        if evaluated:
            conn.execute("INSERT INTO rule_shadow_runs (rule_id, revision, job_id, revision_hash, state, matches, "
                         "would_alert, duplicates, cooled, evaluated_at) VALUES (?, ?, ?, ?, 'evaluated', 1, 1, 0, 0, "
                         "'2026-01-02T00:00:00.000000+00:00')", (rid, rev, e.job, h))
    return replay_id


def contact(e, failure: str | None = None, at: datetime = T0) -> None:
    with e.app.state.db.transaction() as conn:
        record_contact(conn, "src-1", "health_test", at, failure)


def matrix(e, user="user-a", framework="attack", **params) -> dict:
    r = e.c.get(f"{API}/frameworks/{framework}/matrix", params=params, headers=e.h[user])
    assert r.status_code == 200, r.json()
    return r.json()


def cells(m: dict) -> dict[str, dict]:
    return {c["external_id"]: c for c in m["cells"]}


def findings_rows(e) -> list[tuple]:
    with e.app.state.db.transaction() as conn:
        return [tuple(r) for r in conn.execute("SELECT * FROM findings ORDER BY id, version")]


def test_dimensions_are_reported_separately(env):
    contact(env)
    env.cat.put_local_mapping(rule("lm-1", "attack", "T1059", all_of=("command.operator=|",)))
    env.cat.put_local_mapping(rule("lm-2", "attack", "T1105", any_of=("event.action=*",), approved_by=None))
    rid, rev = shadow_rule(env, "T1059")
    h = env.c.get(f"{API}/rules/{rid}/revisions/{rev}", headers=env.h["user-a"]).json()["content_hash"]
    validate(env, rid, rev, h, evaluated=True)
    add_finding(env, "fnd-1", ("T1059", "accepted"))
    add_finding(env, "fnd-2", ("T1059", "rejected"), ("T1105", "pending"))

    m = matrix(env)
    assert m["snapshot"]["version"] == VERSIONS["attack"] and m["active"] is True
    assert m["coverage_config"] == "configured" and m["rules_dimensions"] == "available"
    assert [(t["external_id"], t["techniques"]) for t in m["tactics"]] == [("TA0002", ["T1059", "T1059.001", "T1105"])]
    c = cells(m)
    assert set(c) == {"T1059", "T1059.001", "T1105"}  # tactics, mitigations and retired IDs are not cells

    t = c["T1059"]
    assert t["availability"] == {"state": "available", "reason": None, "required_any_of": ["process_launch"],
                                 "uncovered": [], "sources": {"available": 1}}
    assert t["implementation"] == {"state": "approved", "reason": None,
                                   "counts": {"approved": 1, "approved_for_shadow": 1}}
    assert t["validation"] == {"state": "validated", "reason": None, "replays": 1, "shadow_runs": 1}
    assert t["observation"] == {"findings": 1, "cases": 1}
    assert t["confirmation"] == {"accepted": 1, "rejected": 1, "pending": 0}

    t = c["T1105"]  # declared source is not configured: unavailable; an unapproved mapping rule; nothing observed
    assert t["availability"]["state"] == "unavailable" and t["availability"]["sources"] == {"unavailable": 1}
    assert t["availability"]["uncovered"] == ["network_flow"]
    assert t["implementation"] == {"state": "unapproved", "reason": None, "counts": {"unapproved": 1}}
    assert t["validation"]["state"] == "no_detection_rules"
    assert t["observation"] == {"findings": 0, "cases": 0}
    assert t["confirmation"] == {"accepted": 0, "rejected": 0, "pending": 1}

    t = c["T1059.001"]  # no site mapping: unknown, never unavailable
    assert t["parent"] == "T1059" and t["kind"] == "subtechnique"
    assert t["availability"] == {"state": "unknown", "reason": "no_data_source_mapping", "required_any_of": [],
                                 "uncovered": [], "sources": {}}
    assert t["implementation"]["state"] == "none" and t["validation"]["state"] == "no_detection_rules"


def test_cell_drill_lists_sources_rules_replays_and_findings(env):
    contact(env)
    env.cat.put_local_mapping(rule("lm-1", "attack", "T1059", all_of=("command.operator=|",)))
    rid, rev = shadow_rule(env, "T1059")
    h = env.c.get(f"{API}/rules/{rid}/revisions/{rev}", headers=env.h["user-a"]).json()["content_hash"]
    replay_id = validate(env, rid, rev, h, evaluated=True)
    validate(env, rid, rev, h, evaluated=False)
    add_finding(env, "fnd-1", ("T1059", "accepted"))
    r = env.c.get(f"{API}/frameworks/attack/matrix/T1059", headers=env.h["user-a"])
    assert r.status_code == 200, r.json()
    d = r.json()
    assert [(s["source_id"], s["state"], s["module_status"]) for s in d["sources"]] == [
        ("src-1", "available", "available")]
    assert [(x["kind"], x["rule_id"], x["state"]) for x in d["rules"]] == [
        ("mapping_rule", "lm-1", "approved"), ("detection_rule", rid, "approved_for_shadow")]
    assert d["validation"] == [{"rule_id": rid, "revision": rev, "replay_ids": [replay_id], "replays_unevaluated": 1,
                                "shadow_runs": 1, "shadow_inputs_unavailable": 0, "shadow_match_days": 0}]
    assert d["cell"]["validation"]["replays"] == 1  # a replay that evaluated no run is not validation
    assert [(f["finding_id"], f["case_id"], f["decision"], f["snapshot_matches"]) for f in d["findings"]] == [
        ("fnd-1", env.case, "accepted", True)]
    assert env.c.get(f"{API}/frameworks/attack/matrix/T7777", headers=env.h["user-a"]).status_code == 404
    assert env.c.get(f"{API}/frameworks/attack/matrix/TA0002", headers=env.h["user-a"]).status_code == 422


def test_framework_import_adds_knowledge_only(env):
    contact(env)
    add_finding(env, "fnd-1", ("T1059", "accepted"), ("T1086", "rejected"))
    before_rows = findings_rows(env)
    old = matrix(env)
    assert [u["external_id"] for u in old["unmatched"]] == ["T1086"]
    assert old["unmatched"][0]["retired"] == "revoked"

    b = bundle("attack")
    b["objects"][0]["x_mitre_version"] = "17.2"
    b["objects"].append({"type": "attack-pattern", "id": "attack-pattern--99", "name": "name-T1200",
                         "description": "desc", "x_mitre_is_subtechnique": False,
                         "external_references": [{"source_name": "mitre-attack", "external_id": "T1200"}],
                         "kill_chain_phases": [{"kill_chain_name": "mitre-attack", "phase_name": "execution"}]})
    p = env.tmp / "attack-17.2.json"
    p.write_bytes(json.dumps(b).encode())
    env.cat.import_snapshot("attack", p, sha256=hashlib.sha256(p.read_bytes()).hexdigest(), version="17.2")

    assert findings_rows(env) == before_rows  # the import touched no finding or mapping
    new = matrix(env)
    assert new["snapshot"]["version"] == "17.2" and new["active"] is True
    c = cells(new)
    added = c["T1200"]  # knowledge only: a new technique carries no evidence of any kind
    assert added["implementation"]["state"] == "none" and added["validation"]["state"] == "no_detection_rules"
    assert added["observation"] == {"findings": 0, "cases": 0}
    assert added["confirmation"] == {"accepted": 0, "rejected": 0, "pending": 0}
    assert added["availability"]["state"] == "unavailable"  # the site mapping names it; no source observes it
    # Earlier evidence is unchanged and still attributed; the drill shows it was made against the older snapshot.
    assert c["T1059"]["observation"] == cells(old)["T1059"]["observation"]
    assert c["T1059"]["availability"] == cells(old)["T1059"]["availability"]
    d = env.c.get(f"{API}/frameworks/attack/matrix/T1059", headers=env.h["user-a"]).json()
    assert [(f["catalog_version"], f["snapshot_matches"]) for f in d["findings"]] == [(VERSIONS["attack"], False)]
    # The earlier snapshot stays queryable and is not the active one.
    prior = matrix(env, version=VERSIONS["attack"])
    assert prior["active"] is False and "T1200" not in cells(prior)
    listing = env.c.get(f"{API}/frameworks", headers=env.h["user-a"]).json()
    assert [v["version"] for v in listing["attack"]["versions"]] == [VERSIONS["attack"], "17.2"]
    assert listing["attack"]["active"]["version"] == "17.2"


def test_disconnected_or_disabled_connector_changes_availability_only(env):
    add_finding(env, "fnd-1", ("T1059", "accepted"))
    rows = findings_rows(env)
    mappings = env.c.get(f"{API}/findings/fnd-1/mappings", headers=env.h["user-a"]).json()
    assert cells(matrix(env))["T1059"]["availability"]["state"] == "unknown"  # never contacted

    contact(env)
    first = cells(matrix(env))["T1059"]
    assert first["availability"]["state"] == "available"

    contact(env, failure="source_unavailable", at=T0 + DAY)
    t = cells(matrix(env))["T1059"]
    assert t["availability"]["state"] == "degraded" and t["availability"]["uncovered"] == ["process_launch"]
    src = env.c.get(f"{API}/frameworks/attack/matrix/T1059", headers=env.h["user-a"]).json()["sources"][0]
    assert src["reason"] == "disconnected" and src["last_success_at"].startswith("2026-01-01")

    states = env.app.state.registry.states
    states["file_export"] = states["file_export"].model_copy(update={"status": ModuleStatus.disabled})
    t = cells(matrix(env))["T1059"]
    assert t["availability"]["state"] == "unavailable"
    src = env.c.get(f"{API}/frameworks/attack/matrix/T1059", headers=env.h["user-a"]).json()["sources"][0]
    assert (src["state"], src["reason"]) == ("unavailable", "module_disabled")
    # Every other dimension and every stored finding stays as it was.
    for dim in ("implementation", "validation", "observation", "confirmation"):
        assert t[dim] == first[dim]
    assert findings_rows(env) == rows
    assert env.c.get(f"{API}/findings/fnd-1/mappings", headers=env.h["user-a"]).json() == mappings


def test_observation_scoped_to_callers_cases(env):
    add_finding(env, "fnd-1", ("T1059", "accepted"), ("T1086", "accepted"))
    t = cells(matrix(env, user="user-b"))["T1059"]
    assert t["observation"] == {"findings": 0, "cases": 0}
    assert t["confirmation"] == {"accepted": 0, "rejected": 0, "pending": 0}
    assert matrix(env, user="user-b")["unmatched"] == []
    d = env.c.get(f"{API}/frameworks/attack/matrix/T1059", headers=env.h["user-b"]).json()
    assert d["findings"] == []
    assert cells(matrix(env))["T1059"]["observation"] == {"findings": 1, "cases": 1}


def test_rule_dimensions_unknown_without_rules_module_and_config_unset(env):
    env.app.state.coverage_config = None
    states = env.app.state.registry.states
    states["rules"] = states["rules"].model_copy(update={"status": ModuleStatus.disabled})
    m = matrix(env)
    assert m["coverage_config"] == "config_unset" and m["rules_dimensions"] == "module_unavailable"
    t = cells(m)["T1059"]
    assert t["availability"] == {"state": "unknown", "reason": "config_unset", "required_any_of": [], "uncovered": [],
                                 "sources": {}}
    assert t["implementation"] == {"state": "unknown", "reason": "module_unavailable", "counts": {}}
    assert t["validation"] == {"state": "unknown", "reason": "module_unavailable", "replays": None,
                               "shadow_runs": None}


def test_gates(env):
    h = env.h["user-a"]
    assert env.c.get(f"{API}/frameworks/attack/matrix", params={"version": "99.0"}, headers=h).status_code == 404
    assert env.c.get(f"{API}/frameworks/other/matrix", headers=h).status_code == 422
    assert env.c.get(f"{API}/frameworks/attack/matrix").status_code == 401
    atlas = matrix(env, framework="atlas")  # ATLAS fixtures carry no tactic objects: one "no tactic" column
    assert [(t["external_id"], t["techniques"]) for t in atlas["tactics"]] == [(None, ["AML.T0010", "AML.T0011"])]
    states = env.app.state.registry.states
    states["frameworks"] = states["frameworks"].model_copy(update={"status": ModuleStatus.disabled})
    assert env.c.get(f"{API}/frameworks/attack/matrix", headers=h).status_code == 424
    assert env.c.get(f"{API}/frameworks", headers=h).status_code == 424


def test_rule_technique_references_keep_earlier_hashes_and_are_format_checked():
    base = definition()
    del base["techniques"]
    plain = RuleDefinition.model_validate(base)
    assert content_hash(plain) == content_hash(RuleDefinition.model_validate({**base, "techniques": []}))
    tagged = RuleDefinition.model_validate(definition("T1059"))
    assert content_hash(tagged) != content_hash(plain)  # a technique reference is part of the reviewed revision
    for bad in ("TA0002", "M1038", "t1059", "T1059.1"):
        with pytest.raises(ValueError):
            RuleDefinition.model_validate(definition(bad))
    with pytest.raises(ValueError):
        RuleDefinition.model_validate(definition("T1059", "T1059"))


def test_model_proposal_never_names_techniques():
    class Fake:
        async def run_structured(self, *a, **kw):
            out = RuleDefinition.model_validate(definition("T1059"))
            prov = ModelProvenance(provider="prov-1", model="m-1", produced_at=T0)
            return type("R", (), {"output": out, "provenance": prov})()

    limits = Limits(requests=1, output_retries=0, tool_calls=0, total_tokens=None, timeout_seconds=5)
    out = asyncio.run(propose(Fake(), "request-1", limits))
    assert out.definition.techniques == ()
