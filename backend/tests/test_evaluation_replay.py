"""18B replay evaluation harness: metric formulas on tiny inline labeled structures (opaque ids, not data),
unknown metrics without labels, frozen-revision checks, refusal while production publication is on, and the
harness against the in-process app (15B replay and shadow) with no production write and no label sent anywhere."""

import json
from datetime import UTC, date, datetime

import httpx
import pytest
from test_discovery_api import ANALYTICS, API, at, dev, make_env
from test_rules_api import Spy, approve, definition, propose

from argus.analytics.store import store
from argus.evaluation import pilot
from argus.evaluation import replay_eval as rv

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts", "rules", "commands"})
D = date.fromisoformat


def utc(day: str) -> datetime:
    return datetime.fromisoformat(day).replace(tzinfo=UTC)


def outcome(label, periods=(), matches=None, alerts=None, evaluated=True) -> rv.CaseOutcome:
    return rv.CaseOutcome(label=label, periods=[(utc(s), utc(e)) for s, e in periods], evaluated=evaluated,
                          matches={D(k): v for k, v in (matches or {}).items()},
                          alerts={D(k): v for k, v in (alerts or {}).items()})


# Formulas ----------------------------------------------------------------------------------------------------

def test_day_distance_uses_half_open_periods():
    s, e = utc("2026-01-05"), utc("2026-01-07")  # covers days 5 and 6
    assert [rv.distance_days(D(f"2026-01-{d:02d}"), s, e) for d in (3, 4, 5, 6, 7, 9)] == [2, 1, 0, 0, 1, 3]
    assert rv.in_periods(D("2026-01-06"), [(s, e)]) and not rv.in_periods(D("2026-01-07"), [(s, e)])


def test_bursts_and_burden_stay_unknown_without_inputs():
    days = [{"day": "d-1", "would_alert": 0, "examined": True}, {"day": "d-2", "would_alert": 3, "examined": True},
            {"day": "d-3", "would_alert": 5, "examined": False}]
    b = rv.alert_bursts(days, threshold=2)
    assert (b["days"], b["days_with_alerts"], b["max_per_day"], b["days_above_threshold"]) == (2, 1, 3, 1)
    assert rv.alert_bursts(days, None)["days_above_threshold"] is None
    assert rv.alert_bursts([], 2) == {"state": "unknown", "reason": "no_examined_days"}
    assert rv.analyst_burden(4, 2.5, "measured")["expected_minutes"] == 10.0
    assert rv.analyst_burden(4, None, "unknown") == {"state": "unknown", "reason": "minutes_per_alert_unknown"}


def test_accuracy_and_precision_are_unknown_when_labels_are_missing():
    unlabeled = [outcome(None, matches={"2026-01-05": 2}, alerts={"2026-01-05": 1})]
    assert rv.evidence_accuracy(unlabeled)["state"] == "unknown"
    assert rv.temporal_precision(unlabeled)["state"] == "unknown"
    no_periods = [outcome("positive", matches={"2026-01-05": 2})]  # labeled, but no adjudicated period
    assert rv.evidence_accuracy(no_periods)["excluded"]["positive_without_periods"] == 1
    not_run = [outcome("positive", [("2026-01-05", "2026-01-06")], evaluated=False)]
    assert rv.temporal_precision(not_run)["reason"] == "no_positive_cases_with_periods"
    assert rv.evidence_accuracy([outcome("negative")])["reason"] == "no_matches"


def test_accuracy_and_precision_formulas():
    cases = [
        outcome("positive", [("2026-01-05", "2026-01-07")], matches={"2026-01-05": 2, "2026-01-09": 1},
                alerts={"2026-01-05": 1, "2026-01-09": 1}),
        outcome("positive", [("2026-02-01", "2026-02-02")], matches={}, alerts={}),  # a known incident missed
        outcome("negative", matches={"2026-03-01": 1}, alerts={"2026-03-01": 1}),
        outcome(None, matches={"2026-04-01": 9}, alerts={"2026-04-01": 9}),  # unlabeled: left out, counted
    ]
    acc = rv.evidence_accuracy(cases)
    assert (acc["matches"], acc["matches_in_adjudicated_periods"], acc["value"]) == (4, 2, 0.5)
    assert acc["excluded"]["unlabeled"] == 1
    tp = rv.temporal_precision(cases)
    assert (tp["periods"], tp["periods_detected"], tp["periods_missed"], tp["missed_known_incidents"]) == (2, 1, 1, 1)
    assert (tp["alert_days"], tp["alert_days_in_periods"], tp["false_positive_alert_days"]) == (3, 1, 1)
    assert tp["distance_days_median"] == 0 and tp["day_precision"] == pytest.approx(1 / 3)


# Against the in-process app ----------------------------------------------------------------------------------

@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.spy = Spy()
    e.app.state.alert_publisher = e.spy
    # days 3, 4 and 8 deviate (|z| >= 3), day 6 is examined without a match
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    r = e.c.post(f"{API}/rules", json=definition(), headers=e.h["user-a"]).json()
    e.rule, e.hash = r["rule_id"], r["content_hash"]
    e.seen = []
    e.c.event_hooks["request"].append(lambda req: e.seen.append((req.method, req.url.path, req.content)))
    return e


def evaluation(e, **kw) -> rv.EvaluationInput:
    body = {"evaluation_ref": "eval-1", "revisions": [{"rule_id": e.rule, "revision": 1, "revision_hash": e.hash}],
            "cases": [{"case_ref": "adj-case-1", "adjudication_ref": "adj-ref-1", "approved": True,
                       "label": "positive", "periods": [{"start": at(3).isoformat(), "end": at(5).isoformat()}],
                       "job_ids": [e.job]},
                      {"case_ref": "adj-case-2", "adjudication_ref": "adj-ref-2", "approved": True, "label": None,
                       "job_ids": [e.job]},
                      {"case_ref": "adj-case-3", "adjudication_ref": "adj-ref-3", "approved": False,
                       "label": "negative", "job_ids": [e.job]}],
            "min_forecast_days": 1, "burst_threshold_per_day": 0, **kw}
    return rv.EvaluationInput.model_validate(body)


def counts(e) -> dict:
    with e.db.transaction() as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("alerts", "cases")}


def test_replay_evaluation_against_the_app_without_writes_or_labels_leaving(env, tmp_path):
    e = env
    propose(e, e.rule, 1)
    assert approve(e, e.rule, 1, e.hash).status_code == 200  # approved for shadow (frozen revision)
    before = counts(e)
    e.seen.clear()
    record = rv.run(pilot.Api(e.c, rv.REPLAY_WRITES, e.h["user-a"]), evaluation(e), "in-sha-1")

    assert record["header"]["cases_approved"] == 2 and record["header"]["cases_not_approved"] == 1
    assert record["header"]["label_counts"] == {"positive": 1, "negative": 0, "unknown": 1}
    r = record["revisions"][0]
    assert r["state"] == "evaluated" and r["revision_state"] == "approved_for_shadow"
    t = r["test"]
    assert [c["would_alert"] for c in t["cases"]] == [2, 2] and t["cases"][1]["label"] == "unknown"
    assert t["cases"][0]["bursts"]["days_above_threshold"] == 2 and t["bursts_per_case_max"] == 1
    # matches on days 3, 4 and 8; the period covers days 3-4. The unlabeled case is excluded, not guessed.
    acc = t["evidence_accuracy"]
    assert (acc["matches"], acc["matches_in_adjudicated_periods"], acc["excluded"]["unlabeled"]) == (3, 2, 1)
    tp = t["temporal_precision"]
    assert (tp["periods_detected"], tp["alert_days"], tp["alert_days_in_periods"]) == (1, 2, 1)
    assert t["analyst_burden"]["state"] == "unknown"  # nothing measured or configured
    assert r["shadow"]["state"] == "available" and r["shadow"]["cases"][0]["runs_missing"] == 1  # never shadowed

    assert record["production_writes"]["status"] == "pass" and counts(e) == before and e.spy.calls == []
    posts = [(path, json.loads(body)) for m, path, body in e.seen if m != "GET"]
    assert posts and all(rv.REPLAY_WRITES[0].match(path) for path, _ in posts)
    assert all(set(b) == {"job_ids", "min_forecast_days"} for _, b in posts)  # outcomes never leave the harness
    sent = b"".join(c for *_, c in e.seen)
    for needle in (b"adj-", b"positive", b"label"):
        assert needle not in sent
    assert not any(pilot.MODEL_ROUTES.search(path) for _, path, _ in e.seen)
    paths = pilot.write_record(tmp_path / "store", "eval-1.replay", record, rv.markdown(record))
    assert "evidence_accuracy" in paths[1].read_text()

    burden = rv.run(pilot.Api(e.c, rv.REPLAY_WRITES, e.h["user-a"]), evaluation(e, minutes_per_alert=3.0))
    assert burden["revisions"][0]["test"]["analyst_burden"]["expected_minutes"] == 12.0  # (2 + 2) x 3


def test_a_changed_revision_hash_is_refused(env):
    rec = rv.run(pilot.Api(env.c, rv.REPLAY_WRITES, env.h["user-a"]),
                 evaluation(env, revisions=[{"rule_id": env.rule, "revision": 1, "revision_hash": "0" * 64}]))
    assert rec["revisions"][0] == {"rule_id": env.rule, "revision": 1, "revision_hash": "0" * 64,
                                   "state": "refused", "reason": "revision_hash_mismatch"}
    assert not any(m == "POST" for m, *_ in env.seen)


def test_refuses_to_run_while_production_publication_is_enabled():
    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/alerts/publication"):
            return httpx.Response(200, json={"production_enabled": True})
        if req.url.path.endswith("/alerts"):
            return httpx.Response(200, json={"total": 0, "groups": []})
        return httpx.Response(200, json=[])
    api = pilot.Api(httpx.Client(transport=httpx.MockTransport(answer), base_url="http://argus.invalid"),
                    rv.REPLAY_WRITES)
    inp = rv.EvaluationInput.model_validate({"evaluation_ref": "eval-1", "cases": [], "min_forecast_days": 1,
                                             "revisions": [{"rule_id": "r-1", "revision": 1, "revision_hash": "h"}]})
    with pytest.raises(pilot.HarnessError, match="production_publication_enabled"):
        rv.run(api, inp)


def test_cli_refuses_inputs_or_output_inside_the_checkout(tmp_path, capsys):
    inside = pilot.checkout_root() / "backend" / "pyproject.toml"
    assert rv.main(["--cases", str(inside), "--out", str(tmp_path / "o")]) == 2
    assert "inside_repository" in capsys.readouterr().err
    assert rv.main(["--cases", str(tmp_path / "c.json"), "--out", str(pilot.checkout_root())]) == 2
