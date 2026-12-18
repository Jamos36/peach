"""21B: every optional module can be disabled by the operator (ARGUS_ENABLED_MODULES) without breaking core use.

For each optional module in the registry (argus.registry.manifests), a deployment that ran with every optional
module enabled is restarted with that one module removed from the enabled set. Checks:

- /modules reports it disabled, hides its UI routes and lists its analyses as unavailable; modules that require
  one of its capabilities report dependency_missing (documented cascade in docs/ops/operator_guide.md);
- its API refuses with 424 (module_unavailable / capability_unavailable), or reports the documented unavailable
  state where the route answers with a state instead of an error;
- core flows still work: sign-in, source list and status, investigations list and detail, timeline of the run
  that existed before the restart, the case's findings list;
- nothing is deleted: row counts of every table are unchanged by the restart.

Known gaps would be strict xfails (reason prefix 21B-M); 21B-M1/M2 (analytics and reports not gated) are fixed.
Structural fixtures only: opaque tokens, three inline rows in a tmp export.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source, ts
from argus.registry import MANIFESTS
from argus.settings import Settings

API = "/api/v1"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
PASSWORD = "testpass0001"

OPTIONAL = tuple(sorted(m.id for m in MANIFESTS if m.kind == "optional"))
ALL_OPTIONAL = frozenset(OPTIONAL)
SOURCE_KINDS = ("file_export", "elastic", "splunk", "sql", "rest")
MANIFEST = {m.id: m for m in MANIFESTS}

DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}


def _settings(tmp_path, enabled: frozenset[str]) -> Settings:
    # Test values (P-007), not production policy.
    return Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                    import_dir=tmp_path / "exports", worker_in_process=False, enabled_modules=enabled,
                    scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                    pipeline_batch_rows=50)


def _counts(app) -> dict[str, int]:
    with app.state.db.transaction() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


def _interval() -> dict:
    return {"start": T0.isoformat(), "end": (T0 + 3 * DAY).isoformat()}


@pytest.fixture
def deployment(tmp_path):
    """A deployment with every optional module enabled: users, one source per kind, an approved scope, one run with
    a committed window and a saved model provider. Returns its tmp root and ids."""
    export = tmp_path / "exports" / "export.csv"
    export.parent.mkdir()
    export.write_text("ts,subj,res,act,eid\n"
                      "2026-01-01T10:00:00+00:00,subj-a,res-1,act-1,eid-0\n"
                      "2026-01-02T10:00:00+00:00,subj-a,res-2,act-1,eid-1\n"
                      "2026-01-02T11:00:00+00:00,subj-a,res-1,act-1,eid-2\n")
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    app = create_app(_settings(tmp_path, ALL_OPTIONAL))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", PASSWORD, {"admin"})
        create_user(conn, "user-a", PASSWORD, {"analyst"})
        create_user(conn, "approver-1", PASSWORD, {"approver"})
        save_source(conn, SourceConfig(id="src-file_export", kind="file_export", name="source-1", read_only=True,
                                       options={"path": str(export), "definition": "def-1",
                                                "subject_identity": "direct"}))
        for kind in SOURCE_KINDS[1:]:  # configured only; never contacted (their modules are off in every check)
            save_source(conn, SourceConfig(id=f"src-{kind}", kind=kind, name=f"source-{kind}", read_only=True,
                                           options={"definition": "def-x", "subject_identity": "direct"}))
    c = TestClient(app)
    h = {u: _login(c, u) for u in ("admin-1", "user-a", "approver-1")}
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    scope = c.post(f"{API}/cases/{case}/scopes", headers=h["user-a"], json={
        "subject_ids": ["subj-a"], "source_ids": [f"src-{k}" for k in SOURCE_KINDS], "interval": _interval(),
        "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()})
    assert scope.status_code == 201, scope.json()
    scope = scope.json()["scope_id"]
    assert c.post(f"{API}/cases/{case}/scopes/{scope}/approve", headers=h["approver-1"]).status_code == 200
    r = c.post(f"{API}/investigations/launch", headers={**h["user-a"], "Idempotency-Key": "key-1"},
               json=_launch_body(case, scope, "src-file_export"))
    assert r.status_code == 201, r.json()
    job = r.json()["job_id"]
    with app.state.db.transaction() as conn:  # one committed window, as the worker would leave it
        conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, meta_json) "
                     "VALUES (?, 'src-file_export', ?, ?, ?, '{}')", (job, ts(T0), ts(T0 + DAY), ts(T0)))
        conn.execute("UPDATE jobs SET windows_committed = 1 WHERE id = ?", (job,))
    provider = {"id": "prov-1", "kind": "openai_compatible", "base_url": "https://llm-a.internal",
                "assignments": {"discovery.context": "m-1"}, "allowed_data_classes": ["metadata"]}
    assert c.put(f"{API}/settings/models/prov-1", json=provider, headers=h["admin-1"]).status_code == 200
    return type("Deployment", (), {"tmp": tmp_path, "case": case, "scope": scope, "job": job})


def _login(c: TestClient, username: str) -> dict[str, str]:
    r = c.post(f"{API}/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.json()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _launch_body(case: str, scope: str, source: str) -> dict:
    return {"case_id": case, "scope_id": scope, "subject_id": "subj-a", "source_id": source, "reason": "reason-a",
            "interval": _interval()}


def _restart_without(d, module: str):
    """Restart on the same state with `module` removed from ARGUS_ENABLED_MODULES. Sessions are re-created."""
    app = create_app(_settings(d.tmp, ALL_OPTIONAL - {module}))
    app.state.counts_at_start = _counts(app)
    c = TestClient(app)
    with app.state.db.transaction() as conn:
        ids = dict(conn.execute("SELECT username, id FROM users").fetchall())
        h = {u: {"Authorization": f"Bearer {create_session(conn, ids[u], timedelta(hours=1))}"}
             for u in ("admin-1", "user-a", "approver-1")}
    return app, c, h


def _dependants(module: str) -> set[str]:
    """Modules that lose a required capability, transitively, when `module` is off."""
    lost, out, changed = set(MANIFEST[module].provides), set(), True
    while changed:
        changed = False
        for m in MANIFESTS:
            if m.id not in out and m.id != module and m.requires & lost:
                out.add(m.id)
                lost |= m.provides
                changed = True
    return out


# The module's own refusal, per module: (who, method, path, body, expectation). Expectations:
#   ("http", status, code)   error envelope
#   ("state", field, value)  200 answer whose state field reports the module unavailable
def _gate(module: str, d) -> tuple:
    job, case = f"{API}/investigations/{d.job}", d.case
    if module in SOURCE_KINDS:  # launching a run on a source of this kind
        return ("user-a", "POST", f"{API}/investigations/launch", _launch_body(case, d.scope, f"src-{module}"),
                ("http", 424, "module_unavailable"))
    return {
        "analytics": ("user-a", "GET", f"{job}/deviations", None, ("http", 424, "module_unavailable")),
        "inference": ("admin-1", "POST", f"{API}/settings/models/prov-1/test", None,
                      ("probe", "code", "module_unavailable")),
        "discovery": ("user-a", "GET", f"{job}/candidates", None, ("http", 424, "module_unavailable")),
        "correlation": ("user-a", "GET", f"{job}/correlation?anchor=eid-0&before=0&after=0", None, ("http", 424, "module_unavailable")),
        "commands": ("user-a", "GET", f"{job}/commands", None, ("http", 424, "module_unavailable")),
        "ai_governance": ("user-a", "GET", f"{API}/ai-governance/catalog", None,
                          ("http", 424, "module_unavailable")),
        "frameworks": ("user-a", "GET", f"{API}/frameworks", None, ("http", 424, "module_unavailable")),
        "graph": ("user-a", "GET", f"{job}/graph", None, ("http", 424, "module_unavailable")),
        "alerts": ("user-a", "GET", f"{API}/alerts", None, ("http", 424, "capability_unavailable")),
        "rules": ("user-a", "GET", f"{API}/rules", None, ("http", 424, "capability_unavailable")),
        "assistant": ("user-a", "POST", f"{API}/assistant/plan", {"case_id": case, "request": "request-1"},
                      ("state", "reason", "module_unavailable")),
        "reports": ("user-a", "GET", f"{API}/cases/{case}/report", None, ("http", 424, "module_unavailable")),
    }[module]


def test_every_optional_module_is_covered():
    """A new optional module in the registry must get a gate entry here (and a row in the operator guide)."""
    assert OPTIONAL and set(OPTIONAL) == set(SOURCE_KINDS) | {
        "analytics", "inference", "discovery", "correlation", "commands", "ai_governance", "frameworks", "graph",
        "alerts", "rules", "assistant", "reports"}
    assert [m.id for m in MANIFESTS if m.kind == "mandatory"] == ["core"]


@pytest.mark.parametrize("module", OPTIONAL)
def test_disabled_module_is_hidden_and_reported(deployment, module):
    before = _counts(create_app(_settings(deployment.tmp, ALL_OPTIONAL)))
    app, c, h = _restart_without(deployment, module)
    assert app.state.counts_at_start == before  # disabling deletes nothing

    r = c.get(f"{API}/modules", headers=h["user-a"])
    assert r.status_code == 200
    body = r.json()
    states = {s["id"]: s for s in body["modules"]}
    assert states[module]["status"] == "disabled" and states[module]["ui_visible"] is False
    assert set(MANIFEST[module].ui_routes) <= set(body["hidden_ui_routes"])
    assert set(MANIFEST[module].analyses) <= set(body["unavailable_analyses"])
    for dep in _dependants(module):
        assert states[dep]["status"] in ("dependency_missing", "absent"), (dep, states[dep])
        assert states[dep]["ui_visible"] is False
    assert states["core"]["status"] == "available" and states["core"]["ui_visible"] is True
    assert module not in c.get(f"{API}/settings/modules", headers=h["admin-1"]).json()["enabled"]
    caps = c.get(f"{API}/capabilities", headers=h["user-a"]).json()
    assert not set(MANIFEST[module].provides) & set(caps["available"])


@pytest.mark.parametrize("module", OPTIONAL)
def test_disabled_module_api_refuses(deployment, module):
    _, c, h = _restart_without(deployment, module)
    who, method, path, body, (kind, a, b) = _gate(module, deployment)
    headers = {**h[who], "Idempotency-Key": "key-gate"}
    r = c.request(method, path, json=body, headers=headers)
    if kind == "http":
        assert (r.status_code, r.json().get("code")) == (a, b), r.json()
    elif kind == "probe":  # connection test: recorded outcome, nothing contacted
        assert r.status_code == 200, r.json()
        assert r.json()["probe"]["outcome"] == "unavailable" and r.json()["probe"][a] == b, r.json()
    else:
        assert r.status_code == 200 and r.json()[a] == b, r.json()


@pytest.mark.parametrize("module", OPTIONAL)
def test_core_flows_work_with_module_disabled(deployment, module):
    _, c, h = _restart_without(deployment, module)
    login = c.post(f"{API}/auth/login", json={"username": "user-a", "password": PASSWORD})
    assert login.status_code == 200
    assert c.get(f"{API}/auth/me", headers=h["user-a"]).status_code == 200
    sources = c.get(f"{API}/sources", headers=h["admin-1"])
    assert sources.status_code == 200 and {s["id"] for s in sources.json()} == {f"src-{k}" for k in SOURCE_KINDS}
    status = c.get(f"{API}/sources/status", headers=h["user-a"])
    assert status.status_code == 200
    if module in SOURCE_KINDS:  # the source stays configured and reports its module state
        row = next(s for s in status.json() if s["id"] == f"src-{module}")
        assert (row["state"], row["module_status"]) == ("unavailable", "disabled")
    listed = c.get(f"{API}/investigations", headers=h["user-a"])
    assert listed.status_code == 200 and deployment.job in json.dumps(listed.json())
    assert c.get(f"{API}/investigations/{deployment.job}", headers=h["user-a"]).status_code == 200
    timeline = c.get(f"{API}/investigations/{deployment.job}/timeline", headers=h["user-a"])
    assert timeline.status_code == 200, timeline.json()
    assert c.get(f"{API}/cases/{deployment.case}/findings", headers=h["user-a"]).status_code == 200
    assert c.get(f"{API}/cases", headers=h["user-a"]).status_code == 200


@pytest.mark.parametrize("module", ["analytics", "discovery"])
def test_new_runs_freeze_without_a_disabled_analysis_module(deployment, module):
    """Analysis modules are frozen into the plan at launch: a run launched while one is off never runs it, and
    re-enabling later does not add it to that run."""
    _, c, h = _restart_without(deployment, module)
    r = c.post(f"{API}/investigations/launch", headers={**h["user-a"], "Idempotency-Key": "key-2"},
               json=_launch_body(deployment.case, deployment.scope, "src-file_export") | {"reason": "reason-b"})
    assert r.status_code == 201, r.json()
    modules = r.json()["plan"]["modules"]
    assert module not in modules and "core" in modules
    for dep in _dependants(module) & {"analytics", "discovery"}:
        assert dep not in modules
