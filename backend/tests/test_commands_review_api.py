"""11B API: parsed launches read live within the frozen scope, redacted; frequency comparison with denominators and
unknown history; model summary labelled as a hypothesis (scripted FunctionModel) and its unavailable paths; nothing
with command text persisted. Structural fixtures only: opaque tokens, a handful of inline rows in a tmp export;
encoded payloads and secrets are built at runtime."""

import base64
import csv
import io
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from argus.api.commands_routes import load_commands_config
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.commands import CommandConfig, ReviewConfig, SummaryConfig
from argus.db import SourceConfig, save_source
from argus.inference.config import ModelProvider
from argus.inference.service import Inference, RouteModel
from argus.settings import Settings
from argus.worker import Worker

API = "/api/v1"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
B64 = base64.b64encode("Write-Output tok-1; Write-Output tok-2".encode("utf-16-le")).decode()
PW = "Zq7vLm" + "2RkpT9"  # runtime-built stand-in secret
MARK = "[redacted-" + "secret]"
ENC = f"powershell.exe -NoProfile -EncodedCommand {B64}"
ROWS = [  # ts, subject, image, command line, pid, ppid
    ("2026-01-01T09:00:00+00:00", "subj-a", "cmd.exe", "cmd.exe /c echo tok-1", "10", "1"),
    ("2026-01-02T09:00:00+00:00", "subj-a", "cmd.exe", "cmd.exe /c echo tok-2", "11", "1"),
    ("2026-01-02T09:00:01+00:00", "subj-a", "powershell.exe", ENC, "12", "11"),
    ("2026-01-02T10:00:00+00:00", "subj-a", "mysql", f"mysql -u usr-1 -p{PW} db-1", "13", "1"),
    ("2026-01-02T11:00:00+00:00", "subj-a", "", "", "", ""),  # no process data
    ("2026-01-02T12:00:00+00:00", "subj-b", "powershell.exe", ENC, "14", "1"),  # outside the scope
    ("2026-01-03T09:00:00+00:00", "subj-a", "cmd.exe", "cmd.exe /c echo tok-3", "15", "1"),
]
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"source_event_id": "eid", "device_ref": "dev",
                                                    "process.name": "img", "process.command_line": "cmd",
                                                    "process.pid": "pid", "process.parent_pid": "ppid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 20_000, "max_rows": 100, "max_record_bytes": 2000, "max_field_chars": 1000,
               "max_fields": 10, "max_page_size": 50},
}
PARSE = CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                      max_parent_age=timedelta(days=1), long_command_chars=1000, min_base64_chars=40,
                      min_obfuscation_hits=2)
SUMMARY = SummaryConfig(requests=3, output_retries=1, total_tokens=None, timeout_seconds=10, field_chars=300)
CONFIG = ReviewConfig(parse=PARSE, max_scan_events=100, scan_page_size=50, summary=SUMMARY)
GOOD = {"purpose_hypotheses": [{"purpose": "hyp-1", "confidence": "low", "basis": ["basis-1"]}],
        "flag_notes": [{"code": "encoded_command", "explanation": "note-1"}],
        "benign_alternatives": ["alt-1"], "uncertainty": "unc-1"}


class Script:
    def __init__(self, *outputs):
        self.outputs, self.seen = list(outputs), []

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        self.seen.append(repr(messages))
        out = self.outputs[min(len(self.seen) - 1, len(self.outputs) - 1)]
        return ModelResponse(parts=[ToolCallPart(tool_name="final_result", args=out)])


class ScriptedInference(Inference):
    def __init__(self, script: Script, allowed=("command_text",)):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments={"commands.summary": "m-1"}, allowed_data_classes=allowed)
        super().__init__(Settings(), [provider])
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


@pytest.fixture
def env(tmp_path):
    export = tmp_path / "exports" / "export.csv"
    export.parent.mkdir()
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["ts", "subj", "img", "cmd", "pid", "ppid", "eid", "dev"])
    for i, (ts, subj, img, cmd, pid, ppid) in enumerate(ROWS):
        w.writerow([ts, subj, img, cmd, pid, ppid, f"ev-{i}", "dev-1"])
    export.write_text(buf.getvalue())
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", worker_in_process=False,
                 enabled_modules=frozenset({"file_export", "analytics", "commands", "inference"}),
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    app.state.commands_config = CONFIG
    e = type("Env", (), {})()
    e.script = Script(GOOD)
    app.state.inference_factory = lambda conn, settings: ScriptedInference(e.script)
    tokens = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(export), "definition": "def-1", "subject_identity": "direct",
            "link_template": "https://viewer.internal/doc/{source_id}?loc={raw_locator}"}))
    c = TestClient(app)
    e.c, e.app, e.s, e.h = c, app, s, tokens
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    iv = {"start": T0.isoformat(), "end": (T0 + 3 * DAY).isoformat()}
    r = c.post(f"{API}/cases/{case}/scopes", headers=tokens["user-a"], json={
        "subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv, "purpose": "purpose-a",
        "valid_until": (datetime.now(UTC) + DAY).isoformat()})
    scope = r.json()["scope_id"]
    assert c.post(f"{API}/cases/{case}/scopes/{scope}/approve", headers=tokens["approver-1"]).status_code == 200
    r = c.post(f"{API}/investigations/launch", headers={**tokens["user-a"], "Idempotency-Key": "key-1"}, json={
        "case_id": case, "scope_id": scope, "subject_id": "subj-a", "source_id": "src-1", "reason": "reason-a",
        "interval": iv, "budgets": {}, "test": True})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    worker = Worker(s, app.state.db, app.state.runners)
    assert worker.startup() and worker.run_once() == e.job
    return e


def get(e, what="", user="user-a", **params):
    return e.c.get(f"{API}/investigations/{e.job}/commands{what}", params=params, headers=e.h[user])


def summary(e, locator, user="user-a"):
    return e.c.post(f"{API}/investigations/{e.job}/commands/summary", json={"raw_locator": locator},
                    headers=e.h[user])


def test_page_returns_redacted_parsed_launches_within_scope_only(env):
    r = get(env)
    assert r.status_code == 200, r.json()
    page = r.json()
    assert page["state"] == "available" and page["captures"] == [] and page["captures_state"] == "not_mapped"
    rows = page["commands"]
    assert [row["parsed"]["record_id"] for row in rows] == ["src-1:ev-0", "src-1:ev-1", "src-1:ev-2", "src-1:ev-3",
                                                            "src-1:ev-6"]  # subj-b's row never shown
    assert {row["subject_ref"] for row in rows} == {"subj-a"}
    assert page["without_process"] == 1 and page["withheld"] == 0
    enc = rows[2]
    assert enc["shape"] == "powershell -noprofile -encodedcommand <encoded>"
    assert enc["day"] == "2026-01-02"
    assert "encoded_command" in {i["code"] for i in enc["parsed"]["indicators"]}
    assert enc["parsed"]["lineage"]["ancestors"] == ["src-1:ev-1"]  # parent pid 11 on the same device
    assert enc["link"]["url"] == "https://viewer.internal/doc/src-1?loc=row%3A3"
    body = r.text
    assert PW not in body and MARK in body
    assert "tok-1" not in json.dumps(enc)  # nothing decoded

    day = get(env, window="2026-01-03").json()
    assert [row["parsed"]["record_id"] for row in day["commands"]] == ["src-1:ev-6"]
    assert get(env, subject="subj-b").status_code == 403  # outside the approved scope
    assert get(env, user="user-b").status_code == 404  # not a case member


def test_frequency_has_denominators_comparison_period_and_first_seen(env):
    r = get(env, "/frequency", window="2026-01-02")
    assert r.status_code == 200, r.json()
    f = r.json()
    assert (f["state"], f["history"], f["peers"]) == ("available", "covered", "off")
    assert f["window"] == {"start": "2026-01-02T00:00:00Z", "end": "2026-01-03T00:00:00Z"}
    assert [p["start"][:10] for p in f["comparison"]] == ["2026-01-01", "2026-01-03"]
    by = {s["shape"]: s for s in f["shapes"]}
    enc = by["powershell -noprofile -encodedcommand <encoded>"]
    assert enc["window"] == {"numerator": 1, "denominator": 3}
    assert enc["history"] == {"numerator": 0, "denominator": 2}
    assert enc["first_seen_in_run"] is True
    cmd = by["cmd /c <code>"]
    assert (cmd["window"]["numerator"], cmd["history"]["numerator"], cmd["first_seen_in_run"]) == (1, 2, False)
    assert PW not in r.text and B64[:16] not in r.text

    whole = get(env, "/frequency").json()
    assert whole["history"] == "not_applicable" and whole["comparison"] == []


def test_frequency_history_unknown_when_not_covered_or_over_the_scan_bound(env):
    with env.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ? AND window_start LIKE '2026-01-03%'", (env.job,))
    f = get(env, "/frequency", window="2026-01-02").json()
    assert f["history"] == "not_covered"
    assert all(s["history"] is None and s["first_seen_in_run"] is None for s in f["shapes"])
    assert all(s["window"] is not None for s in f["shapes"])

    env.app.state.commands_config = CONFIG.model_copy(update={"max_scan_events": 2})
    f = get(env, "/frequency", window="2026-01-02").json()
    assert f["history"] == "scan_bound" and f["max_scan_events"] == 2
    assert all(s["window"] is None and s["history"] is None for s in f["shapes"])


def test_summary_is_labelled_hypothesis_and_never_sees_encoded_content_or_secrets(env):
    r = summary(env, "row:3")
    assert r.status_code == 200, r.json()
    v = r.json()
    assert (v["state"], v["label"]) == ("complete", "model_hypothesis")
    s = v["summary"]
    assert s["label"] == "model_hypothesis" and s["record_id"] == "src-1:ev-2"
    assert s["purpose_hypotheses"][0]["confidence"] == "low"
    assert s["model_provenance"]["prompt_version"] == "commands.summary/1"
    sent = env.script.seen[0]
    assert B64 not in sent and B64[:16] not in sent and "<encoded content: not decoded>" in sent

    summary(env, "row:4")
    assert PW not in env.script.seen[-1]


def test_summary_rejects_explanations_for_flags_the_record_does_not_carry(env):
    bad = {**GOOD, "flag_notes": [{"code": "char_codes", "explanation": "note-1"}]}
    env.script = Script(bad, bad)
    v = summary(env, "row:1").json()
    assert (v["state"], v["reason"]) == ("failed", "invalid_model_output")


def test_summary_unavailable_paths(env):
    env.app.state.inference_factory = lambda conn, s: Inference(s, [])
    assert summary(env, "row:3").json() == {"state": "unavailable", "reason": "route_not_configured",
                                            "label": "model_hypothesis", "summary": None}
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(env.script, allowed=("event_fields",))
    assert summary(env, "row:3").json()["reason"] == "data_class_not_allowed"
    env.app.state.commands_config = CONFIG.model_copy(update={"summary": None})
    assert summary(env, "row:3").json()["reason"] == "summary_unset"
    env.app.state.commands_config = CONFIG
    assert summary(env, "row:5").json()["reason"] == "no_process_record"
    assert summary(env, "row:6").json()["reason"] == "record_unauthorized"  # subj-b row: the adapter refuses
    env.app.state.commands_config = None
    assert summary(env, "row:3").json()["reason"] == "config_unset"
    assert get(env).json()["state"] == "config_unset"


def test_commands_module_required(env, tmp_path):
    env.app.state.registry.states.pop("commands")
    assert get(env).status_code == 424


def test_site_config_needs_an_approved_file(tmp_path):
    s = Settings(state_dir=tmp_path / "state", config_dir=tmp_path)
    assert load_commands_config(s) is None
    envelope = {"approved": False, "approved_by": "reviewer-1", "version": "v-1",
                "config": json.loads(CONFIG.model_dump_json())}
    (tmp_path / "commands.json").write_text(json.dumps(envelope))
    assert load_commands_config(s) is None
    (tmp_path / "commands.json").write_text(json.dumps({**envelope, "approved": True}))
    assert load_commands_config(s) == CONFIG


def test_nothing_with_command_text_is_persisted(env):
    get(env)
    get(env, "/frequency", window="2026-01-02")
    summary(env, "row:3")
    summary(env, "row:4")
    needles = ("tok-1", "tok-2", "NoProfile", "noprofile", B64[:16], PW, "<encoded>", "echo", "hyp-1", "mysql")
    with env.app.state.db.transaction() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for t in tables:
            for row in conn.execute(f'SELECT * FROM "{t}"'):
                text = " ".join(str(v) for v in row)
                assert not [n for n in needles if n in text], t
    assert not env.s.scratch_dir.exists() or not any(p.is_file() for p in env.s.scratch_dir.rglob("*"))
