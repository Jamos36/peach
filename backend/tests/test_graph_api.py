"""14A API: the graph of a real two-subject run read live inside the frozen scope, shared device context with no
account-account edge, identities outside the run never revealed, truncation, table equivalence, gates, nothing
stored. Structural fixtures only: opaque tokens, a handful of inline rows in a tmp export."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_graph_build import config

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid",
                                                    "device_ref": "dev"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
ROWS = [  # ts, subject, device, resource
    ("2026-01-01T09:00:00+00:00", "subj-x", "dev-1", "res-x"),  # in the scope, not in the run
    ("2026-01-01T10:00:00+00:00", "subj-a", "dev-1", "res-1"),
    ("2026-01-01T11:00:00+00:00", "subj-b", "dev-1", "res-2"),
    ("2026-01-01T12:00:00+00:00", "subj-a", "dev-1", "res-3"),
    ("2026-01-01T13:00:00+00:00", "subj-a", "dev-2", "res-4"),
]
MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "correlation", "graph"})


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


def make_env(tmp_path, modules=MODULES):
    imp = tmp_path / "imports"
    imp.mkdir()
    (imp / "export.csv").write_text("ts,subj,dev,res,act,eid\n" + "".join(
        f"{t},{s},{d},{r},act-1,eid-{i}\n" for i, (t, s, d, r) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=imp, worker_in_process=False, enabled_modules=modules, scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    assert app.state.graph_config is None  # no site file
    app.state.graph_config = config()
    e = type("Env", (), {})()
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(imp / "export.csv"), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e.c, e.app, e.db, e.h = c, app, app.state.db, h
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    body = {"subject_ids": ["subj-a", "subj-b", "subj-x"], "source_ids": ["src-1"], "interval": iv(0, 2),
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    scope = c.post(f"{API}/cases/{e.case}/scopes", json=body, headers=h["user-a"]).json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{scope}/approve", headers=h["approver-1"]).status_code == 200
    sel = c.post(f"{API}/cases/{e.case}/selections", json={"method": "pasted", "text": "subj-a subj-b"},
                 headers=h["user-a"]).json()
    r = c.post(f"{API}/selections/{sel['selection_id']}/launch", headers={**h["user-a"], "Idempotency-Key": "k-1"},
               json={"scope_id": scope, "source_ids": ["src-1"], "interval": iv(0, 2), "reason": "reason-a"})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    w = Worker(s, app.state.db, app.state.runners)
    assert w.startup() and w.run_once() == e.job
    return e


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def get(e, path="graph", user="user-a", **params):
    return e.c.get(f"{API}/investigations/{e.job}/{path}", params=params, headers=e.h[user])


def table_names(e) -> set[str]:
    with e.db.transaction() as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_run_graph_with_shared_device_and_no_account_edge(env):
    before = table_names(env)
    r = get(env, depth=2)
    assert r.status_code == 200, r.json()
    g = r.json()["graph"]
    accounts = {n["node_id"] for n in g["nodes"] if n["kind"] == "account"}
    assert accounts == {"acct:subj-a", "acct:subj-b"}
    dev1 = next(n for n in g["nodes"] if n["label"] == "dev-1")
    assert dev1["ownership"] == "shared" and dev1["accounts"] == ["acct:subj-a", "acct:subj-b"]
    (s,) = [x for x in g["shared_infrastructure"] if x["node_id"] == dev1["node_id"]]
    assert s["label"] == "shared infrastructure — not evidence of collaboration"
    assert not [e for e in g["edges"] if e["source"] in accounts and e["target"] in accounts]
    for e in g["edges"]:
        start, end = (datetime.fromisoformat(e["period"][k]) for k in ("start", "end"))
        assert start < end and e["source_ids"] == ["src-1"] and e["basis"]
    used = [e for e in g["edges"] if e["kind"] == "used_on" and e["target"] == dev1["node_id"]]
    assert {e["basis"] for e in used} == {"direct_subject_reference"} and all(e["ambiguous"] for e in used)
    assert len(g["table"]["edges"]) == len(g["edges"]) and len(g["table"]["nodes"]) == len(g["nodes"])
    assert g["inputs"]["sources"][0]["state"] == "complete" and g["inputs"]["rows"] == 4
    assert "subj-x" not in r.text and "res-x" not in r.text  # outside the run: never read or revealed
    assert table_names(env) == before  # nothing stored


def test_node_neighborhood_and_truncation(env):
    env.app.state.graph_config = config(max_neighbors=1)
    r = get(env, "graph/node/acct:subj-a", depth=1)
    assert r.status_code == 200, r.json()
    g = r.json()["graph"]
    assert g["anchor"] == "acct:subj-a" and len(g["edges"]) == 1
    assert g["truncation"]["neighbors_omitted"] == 4  # dev-1, dev-2 and three resources; one followed


def test_scope_is_never_widened(env):
    assert get(env, "graph/node/acct:subj-x").status_code == 404  # in the scope, not in the run
    assert get(env, anchor="acct:subj-q").json()["code"] == "node_not_found"
    assert get(env, depth=4).json()["code"] == "depth_too_large"
    assert get(env, kinds="person").json()["code"] == "invalid_kinds"
    g = get(env, anchor="acct:subj-a", depth=1, kinds="device").json()["graph"]
    assert {n["kind"] for n in g["nodes"]} == {"account", "device"}


def test_gates(env, tmp_path):
    assert get(env, user="user-b").status_code == 404  # not a case member
    env.app.state.graph_config = None
    assert get(env).json()["state"] == "config_unset"


def test_expired_run_data(env):
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    assert get(env).json()["state"] == "expired"


def test_module_unavailable(tmp_path):
    e = make_env(tmp_path, MODULES - {"graph"})
    assert get(e).status_code == 424
