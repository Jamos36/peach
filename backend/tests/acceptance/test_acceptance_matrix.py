"""21A: the release acceptance matrix (docs/validation/release_acceptance.md) is consistent with tasks.json and
progress.json, every local check it cites exists, and no untested connector is marked verified. Checked with
deploy/tools/acceptance_matrix.py; the negative cases run the tool over a tiny structural repository in tmp."""

import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.acceptance

REPO = Path(__file__).resolve().parents[3]
D = "21A-" + "D"  # assembled at runtime: this file must not name defect ids the real matrix would then require


def _tool():
    spec = importlib.util.spec_from_file_location("acceptance_matrix", REPO / "deploy" / "tools" /
                                                  "acceptance_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_release_matrix_is_consistent_with_tasks_and_progress():
    problems = _tool().check(REPO)
    assert problems == [], "\n".join(problems) + "\nfix docs/validation/release_acceptance.md " \
                                                 "(python deploy/tools/acceptance_matrix.py)"


# Negative cases over a tiny structural repository ------------------------------------------------------------

GOOD_ROWS = {
    "T1": ("QA", "done", "`backend/tests/acceptance/test_x.py::test_one`", "-", "accepted (local)"),
    "T2": ("Data", "site_pending", "`backend/tests/acceptance/test_x.py`", "real export", "site pending: export"),
    "T3": ("Lead", "-", "", "not started", "open"),
}
CONNECTORS = [("PostgreSQL", "sql", "verified locally (throwaway server)"), ("Splunk", "splunk", "unverified")]


def _repo(tmp: Path, rows=GOOD_ROWS, connectors=CONNECTORS, exceptions=f"- {D}1: defect-1",
          overall="locally accepted; site acceptance pending", note="PostgreSQL 17 verified locally") -> Path:
    tests = tmp / "backend" / "tests" / "acceptance"
    tests.mkdir(parents=True)
    (tests / "test_x.py").write_text(f'def test_one():\n    """{D}1"""\n', encoding="utf-8")
    (tmp / "tasks.json").write_text(json.dumps([{"id": t, "owner": r[0]} for t, r in GOOD_ROWS.items()]))
    progress = {t: {"status": r[1]} for t, r in GOOD_ROWS.items() if r[1] != "-"}
    progress["03D"] = {"status": "site_pending", "note": note}
    (tmp / "progress.json").write_text(json.dumps(progress))
    doc = tmp / "docs" / "validation" / "release_acceptance.md"
    doc.parent.mkdir(parents=True)
    lines = [f"**Overall status: {overall}**", "", "## Task traceability", "",
             "| Task | Owner | Status | Local checks | Blockers | Verdict |", "|---|---|---|---|---|---|"]
    lines += [f"| {t} | {' | '.join(r)} |" for t, r in rows.items()]
    lines += ["", "## Connectors", "", "| Connector | Adapter | Verdict |", "|---|---|---|"]
    lines += [f"| {' | '.join(c)} |" for c in connectors]
    lines += ["", "## Exceptions", "", exceptions, ""]
    doc.write_text("\n".join(lines), encoding="utf-8")
    return tmp


def test_tool_accepts_a_consistent_structural_repository(tmp_path):
    assert _tool().check(_repo(tmp_path)) == []


@pytest.mark.parametrize("change, expected", [
    ({"rows": {k: v for k, v in GOOD_ROWS.items() if k != "T3"}}, "T3: listed 0 times"),
    ({"rows": {**GOOD_ROWS, "T9": ("QA", "-", "", "x", "open")}}, "T9: not a task"),
    ({"rows": {**GOOD_ROWS, "T1": ("QA", "review", "`backend/tests/acceptance/test_x.py`", "-",
                                   "local pass; gated")}}, "T1: status 'review' != progress.json 'done'"),
    ({"rows": {**GOOD_ROWS, "T2": ("Data", "site_pending", "`backend/tests/acceptance/test_x.py`", "real export",
                                   "accepted (local)")}}, "T2: verdict"),
    ({"rows": {**GOOD_ROWS, "T2": ("Data", "site_pending", "`backend/tests/acceptance/test_x.py`", "-",
                                   "site pending")}}, "T2: site_pending task must name its blocker"),
    ({"rows": {**GOOD_ROWS, "T1": ("QA", "done", "`backend/tests/acceptance/test_x.py::test_two`", "-",
                                   "accepted (local)")}}, "T1: missing test"),
    ({"rows": {**GOOD_ROWS, "T1": ("Ops", "done", "`backend/tests/acceptance/test_x.py`", "-",
                                   "accepted (local)")}}, "T1: owner"),
    ({"connectors": [*CONNECTORS, ("Elasticsearch", "elastic", "verified locally (throwaway server)")]},
     "connector Elasticsearch: marked verified without local evidence"),
    ({"connectors": [("Splunk", "splunk", "verified")]}, "connector Splunk: verdict 'verified'"),
    ({"note": "PostgreSQL unverified"}, "connector PostgreSQL: 03D progress note does not record"),
    ({"exceptions": "none"}, f"{D}1: named in backend/tests/acceptance but not listed"),
    ({"exceptions": f"- {D}1\n- {D}7"}, f"{D}7: listed under Exceptions but no acceptance test"),
    ({"overall": "accepted"}, "overall status must be"),
])
def test_tool_reports_each_inconsistency(tmp_path, change, expected):
    problems = _tool().check(_repo(tmp_path, **change))
    assert any(p.startswith(expected) or expected in p for p in problems), problems
