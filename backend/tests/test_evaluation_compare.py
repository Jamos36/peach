"""18C configuration comparison harness: metric formulas on tiny inline structures (opaque ids, not data), leakage
refusal, unseen-family logic, unknown metrics when inputs are missing, the read-only collection against the
in-process app and the CLI guards. Nothing here is evaluation data; the real inputs come from the site."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_discovery_api import ANALYTICS, API, CONFIG, dev, make_env

from argus.analytics.store import store
from argus.evaluation import compare_configs as cc
from argus.evaluation import pilot

D0 = datetime(2026, 1, 1, tzinfo=UTC)
KEY = bytes(range(32))  # operator record key (test value)


def t(day: int) -> datetime:
    return D0 + timedelta(days=day)


def w(rank: int, subject: str, start: int, end: int) -> cc.Window:
    return cc.Window(rank=rank, subject=cc.subject_hash(subject, KEY), start=t(start), end=t(end))


def scope(label, periods=(), windows=(), measured=None, case=1, family=None) -> cc.Scope:
    return cc.Scope(case=case, label=label, family=family,
                    periods=[(t(s), t(e), frozenset(cc.subject_hash(x, KEY) for x in subj)) for s, e, subj in periods],
                    windows=list(windows), measured_minutes=measured)


# Formulas ----------------------------------------------------------------------------------------------------

def test_budget_takes_top_k_per_subject_or_per_case():
    ws = [w(1, "subj-a", 1, 2), w(2, "subj-a", 3, 4), w(3, "subj-b", 5, 6), w(4, "subj-a", 7, 8)]
    assert [x.rank for x in cc.within_budget(ws, "top_k_per_subject", 2)] == [1, 2, 3]
    assert [x.rank for x in cc.within_budget(ws, "top_k_per_case", 2)] == [1, 2]


def test_relevance_uses_tolerance_and_optional_subjects():
    period = (t(10), t(12), frozenset())
    assert cc.relevant(w(1, "subj-a", 11, 12), [period], 0)
    assert not cc.relevant(w(1, "subj-a", 12, 13), [period], 0)  # half-open: touching is not overlapping
    assert cc.relevant(w(1, "subj-a", 12, 13), [period], 1)  # each window is widened by the tolerance
    assert not cc.relevant(w(1, "subj-a", 13, 14), [period], 1)
    scoped = (t(10), t(12), frozenset({cc.subject_hash("subj-b", KEY)}))
    assert not cc.relevant(w(1, "subj-a", 10, 11), [scoped], 0)
    assert cc.relevant(w(1, "subj-b", 10, 11), [scoped], 0)


def test_precision_missed_and_their_denominators():
    scopes = [
        scope("positive", [(10, 12, ())], [w(1, "subj-a", 10, 11), w(2, "subj-a", 20, 21), w(3, "subj-a", 30, 31)]),
        scope("positive", [(40, 41, ())], [w(1, "subj-a", 50, 51), w(2, "subj-a", 40, 41)], case=2),  # rank 2 only
        scope("negative", (), [w(1, "subj-a", 5, 6)], case=3),
        scope(None, (), [w(1, "subj-a", 5, 6)], case=4),  # unlabeled: excluded and counted
    ]
    p = cc.precision_at_budget(scopes, "top_k_per_case", 1, 0)
    assert (p["windows_in_budget"], p["relevant"], p["value"]) == (3, 1, pytest.approx(1 / 3))
    assert (p["budget_slots"], p["labeled_cases"], p["excluded"]["unlabeled"]) == (3, 3, 1)
    m = cc.missed_cases(scopes, "top_k_per_case", 1, 0)
    assert (m["positive_cases"], m["missed_within_budget"], m["missed_any_rank"]) == (2, 1, 0)
    assert cc.missed_cases(scopes, "top_k_per_case", 2, 0)["missed_within_budget"] == 0


def test_metrics_are_unknown_without_labels_or_windows():
    assert cc.precision_at_budget([scope(None)], "top_k_per_case", 3, 0)["state"] == "unknown"
    assert cc.precision_at_budget([scope("negative")], "top_k_per_case", 3, 0)["value"] is None  # nothing surfaced
    assert cc.missed_cases([scope("negative"), scope("positive")], "top_k_per_case", 3, 0)["state"] == "unknown"


def test_review_minutes_basis_measured_configured_or_unknown():
    measured = cc.review_minutes([scope("negative", (), [w(1, "subj-a", 1, 2)], measured=7.5)],
                                 "top_k_per_case", 2, None)
    assert (measured["state"], measured["total_minutes"], measured["by_basis"]) == ("available", 7.5, {"measured": 1})
    configured = cc.review_minutes([scope("negative", (), [w(1, "subj-a", 1, 2), w(2, "subj-a", 3, 4)])],
                                   "top_k_per_case", 2, 4.0)
    assert (configured["total_minutes"], configured["by_basis"]) == (8.0, {"configured": 1})
    mixed = cc.review_minutes([scope("negative", measured=3.0), scope("negative", case=2)], "top_k_per_case", 2, None)
    assert mixed["state"] == "partial" and mixed["total_minutes"] is None and mixed["by_basis"]["unknown"] == 1


def test_tokens_are_unknown_when_any_run_lacks_usage():
    ok = {"input_tokens": 3, "output_tokens": 2, "requests": 1, "unmeasured_requests": 0}
    assert cc.token_totals([ok, ok])["tokens"] == 10
    unknown = cc.token_totals([ok, None])
    assert unknown["state"] == "unknown" and unknown["runs_without_usage"] == 1


# Split and leakage ---------------------------------------------------------------------------------------------

def case(i, split, family=None, label="positive", start=10, end=20, periods=None, **kw) -> dict:
    periods = ((start + 2, start + 3),) if periods is None else periods
    return {"case_ref": f"case-{i}", "adjudication_ref": f"adj-{i}", "family": family, "split": split,
            "selection_method": "method-1", "label": label,
            "periods": [{"start": t(s).isoformat(), "end": t(e).isoformat()} for s, e in periods],
            "interval": {"start": t(start).isoformat(), "end": t(end).isoformat()},
            "job_ids": {"cfg-a": [f"job-{i}"]}, **kw}


def inp(cases, tuning=None, **kw) -> cc.ComparisonInput:
    body = {"comparison_ref": "cmp-1", "selection_description": "description-1",
            "tuning": tuning or {"families": [], "periods": []}, "cases": cases,
            "configurations": [{"label": "cfg-a", "collection_file": "/nonexistent/a.json"}],
            "budget": {"kind": "top_k_per_case", "k": 2}, "tolerance_days": 0,
            "record_key_file": "/nonexistent/record.key", **kw}
    return cc.ComparisonInput.model_validate(body)


def test_held_out_cases_must_be_later_or_of_a_disjoint_family():
    tuning = [case(1, "tuning", "fam-x", start=0, end=30)]
    assert cc.check_split(inp([*tuning, case(2, "held_out", "fam-x", start=30, end=40)])) == {2: "later_period"}
    assert cc.check_split(inp([*tuning, case(2, "held_out", "fam-y", start=5, end=9)])) == {2: "disjoint_family"}
    with pytest.raises(pilot.HarnessError, match="leakage"):
        cc.check_split(inp([*tuning, case(2, "held_out", "fam-x", start=20, end=40)]))
    with pytest.raises(pilot.HarnessError, match="leakage"):  # negatives carry no family: only later periods
        cc.check_split(inp([*tuning, case(2, "held_out", None, "negative", start=20, end=40, periods=())]))
    with pytest.raises(pilot.HarnessError, match="leakage"):  # same case on both sides
        cc.check_split(inp([*tuning, {**case(2, "held_out", "fam-y", start=40, end=50), "case_ref": "case-1"}]))


def test_declared_tuning_periods_and_families_count_and_must_exist():
    declared = {"families": ["fam-y"], "periods": [{"start": t(0).isoformat(), "end": t(30).isoformat()}]}
    with pytest.raises(pilot.HarnessError, match="leakage"):
        cc.check_split(inp([case(2, "held_out", "fam-y", start=5, end=9)], tuning=declared))
    with pytest.raises(pilot.HarnessError, match="tuning_undeclared"):
        cc.check_split(inp([case(2, "held_out", "fam-y")]))


def test_a_family_used_in_tuning_cannot_be_flagged_unseen():
    tuning = [case(1, "tuning", "fam-x", start=0, end=30)]
    with pytest.raises(pilot.HarnessError, match="unseen_family_used_in_tuning"):
        cc.check_split(inp([*tuning, case(2, "held_out", "fam-x", start=30, end=40)], unseen_families=["fam-x"]))


def test_unseen_discovery_is_not_evaluable_without_unseen_held_out_positives():
    scopes = [scope("positive", [(10, 12, ())], [w(1, "subj-a", 10, 11)], family="fam-x")]
    assert cc.unseen_discovery(scopes, (), "top_k_per_case", 1, 0) == {
        "state": "not_evaluable", "reason": "no_unseen_families_flagged"}
    assert cc.unseen_discovery(scopes, ("fam-z",), "top_k_per_case", 1, 0)["reason"] == (
        "no_held_out_positive_cases_in_unseen_families")
    got = cc.unseen_discovery(scopes, ("fam-x",), "top_k_per_case", 1, 0)
    assert got["state"] == "available" and got["cases"] == 1 and got["missed"]["missed_within_budget"] == 0


# Collection against the in-process app ---------------------------------------------------------------------

def envelope(path: Path, config) -> Path:
    path.write_text(json.dumps({"approved": True, "approved_by": "approval-1", "version": "v-1",
                                "config": config.model_dump(mode="json")}))
    return path


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    e.seen = []
    e.c.event_hooks["request"].append(lambda req: e.seen.append((req.method, req.url.path)))
    return e


def key_file(directory: Path) -> Path:
    path = directory / "record.key"
    path.write_bytes(KEY)
    return path


def spec(e, tmp_path, analytics=ANALYTICS) -> cc.CollectSpec:
    return cc.CollectSpec.model_validate({"record_key_file": str(key_file(tmp_path)),
        "label": "cfg-a", "analytics_file": str(envelope(tmp_path / "analytics.json", analytics)),
        "discovery_file": str(envelope(tmp_path / "discovery.json", CONFIG)), "job_ids": [e.job]})


def test_collection_reads_rankings_without_writes_or_model_calls(env, tmp_path):
    rec = cc.collect(cc.collect_api(env.c, env.h["user-a"]), spec(env, tmp_path))
    job = rec["jobs"][env.job]
    assert job["analytics"]["state"] == "match" and job["discovery"]["state"] == "consistent"
    assert job["candidates"]["state"] == "available"
    assert [x["rank"] for x in job["candidates"]["windows"]] == [1, 2]
    assert job["candidates"]["windows"][0]["subject"] == cc.subject_hash("subj-a", KEY)
    assert "subj-a" not in json.dumps(rec)
    assert rec["configuration"]["discovery"]["config_hash"] and rec["deployment"]["app_version"]
    assert all(m == "GET" for m, _ in env.seen)
    model = [p for _, p in env.seen if pilot.MODEL_ROUTES.search(p)]
    assert model == [f"{API}/investigations/{env.job}/candidates"]  # the only allowed, statistics-only read
    with pytest.raises(pilot.HarnessError, match="model_route_refused"):
        cc.collect_api(env.c, env.h["user-a"]).post(f"{API}/investigations/{env.job}/candidates/c-1/review")


def test_collection_flags_runs_made_under_another_analytics_configuration(env, tmp_path):
    other = ANALYTICS.model_copy(update={"lookback_days": 9})
    rec = cc.collect(cc.collect_api(env.c, env.h["user-a"]), spec(env, tmp_path, other))
    assert rec["jobs"][env.job]["analytics"] == {"state": "mismatch", "fields": ["lookback_days"]}


def test_unapproved_configuration_files_are_refused(env, tmp_path):
    s = spec(env, tmp_path)
    body = json.loads(s.discovery_file.read_text())
    s.discovery_file.write_text(json.dumps({**body, "approved": False}))
    with pytest.raises(pilot.HarnessError, match="configuration_not_approved"):
        cc.collect(cc.collect_api(env.c, env.h["user-a"]), s)


# Comparison end to end (offline, from collections) ------------------------------------------------------------

def collection(label: str, windows: dict[str, list], analytics="match", usage=None) -> dict:
    jobs = {job: {"analytics": {"state": analytics}, "discovery": {"state": "consistent"},
                  "candidates": {"state": "available", "windows": [
                      {"rank": r, "subject": cc.subject_hash(s, KEY), "start": t(a).isoformat(), "end": t(b).isoformat(),
                       "gap_days": 0} for r, s, a, b in ws]},
                  "usage": usage if usage is not None else {"input_tokens": 1, "output_tokens": 1, "requests": 1,
                                                            "unmeasured_requests": 0},
                  "reconciliation": {"state": "complete", "subject_days": 10, "omitted_subject_days": 0}}
            for job, ws in windows.items()}
    return {"kind": "argus.config_collection", "record_key_id": cc.key_id(KEY), "configuration": {"label": label, "analytics": {"config_hash": "h-a"},
                                                                  "discovery": {"config_hash": "h-" + label},
                                                                  "rules": []},
            "deployment": {"app_version": "0.0.0", "contracts": {}}, "jobs": jobs}


def test_comparison_record_states_denominators_and_sample_only(tmp_path):
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    cases = [case(1, "tuning", "fam-x", start=0, end=30),
             {**case(2, "held_out", "fam-x", start=30, end=40, periods=((32, 33),)),
              "job_ids": {"cfg-a": ["job-2a"], "cfg-b": ["job-2b"]}},
             {**case(3, "held_out", "fam-new", start=30, end=40, periods=((35, 36),)),
              "job_ids": {"cfg-a": ["job-3a"], "cfg-b": ["job-3b"]}},
             {**case(4, "held_out", None, None, start=30, end=40, periods=()), "job_ids": {"cfg-a": ["job-4a"]}}]
    a = collection("cfg-a", {"job-2a": [(1, "subj-a", 32, 33)], "job-3a": [(1, "subj-a", 30, 31)],
                             "job-4a": []})
    b = collection("cfg-b", {"job-2b": [(1, "subj-a", 38, 39)], "job-3b": [(1, "subj-a", 35, 36)]},
                   analytics="mismatch")
    files = {}
    for name, body in (("a", a), ("b", b)):
        files[name] = store_dir / f"{name}.json"
        files[name].write_text(json.dumps(body))
    cfg = inp(cases, unseen_families=["fam-new"], min_cases_per_family=2,
              configurations=[{"label": "cfg-a", "collection_file": str(files["a"])},
                              {"label": "cfg-b", "collection_file": str(files["b"])}])
    log = [cc.ReviewLogEntry(case_ref="case-2", configuration="cfg-a", started_at=t(40),
                             ended_at=t(40) + timedelta(minutes=12))]
    rec = cc.compare(cfg, {lbl: json.loads(files[n].read_text()) for lbl, n in (("cfg-a", "a"), ("cfg-b", "b"))},
                     log, key=KEY)

    assert rec["label_counts"]["held_out"] == {"fam-x": {"positive": 1}, "fam-new": {"positive": 1},
                                               "(none)": {"unknown": 1}}
    assert rec["selection_bias"]["underrepresented_families"] == ["fam-new", "fam-x"]
    assert rec["selection_bias"]["unseen_families_without_held_out_cases"] == []
    ra, rb = rec["configurations"]
    # cfg-b's runs were made under another analytics configuration: excluded and counted, so nothing is paired
    assert rb["excluded_cases"] == {"analytics_mismatch": 2, "not_collected": 1}
    assert rec["paired_cases"] == 0 and ra["metrics"]["precision_at_budget"]["state"] == "unknown"
    alone = ra["metrics_unpaired"]
    assert (alone["precision_at_budget"]["relevant"], alone["precision_at_budget"]["windows_in_budget"]) == (1, 2)
    assert alone["missed_cases"]["missed_within_budget"] == 1
    assert alone["unseen_discovery"]["state"] == "available" and alone["unseen_discovery"]["cases"] == 1
    minutes = alone["review_minutes"]  # one scope measured from analyst timestamps, the others unknown
    assert (minutes["state"], minutes["measured_minutes"], minutes["by_basis"]) == (
        "partial", 12.0, {"measured": 1, "unknown": 2})
    assert ra["tokens"]["tokens"] == 6 and ra["versions"]["discovery_config_hash"] == "h-cfg-a"
    md = cc.markdown(rec)
    assert "Sample only" in md and "no generalization" in md and "denominator" in md
    for secret in ("case-2", "adj-2", "subj-a"):
        assert secret not in md and secret not in json.dumps(rec)

    body = {**json.loads(cfg.model_dump_json()), "record_key_file": str(key_file(store_dir))}
    (store_dir / "cmp.json").write_text(json.dumps(body))
    assert cc.main(["compare", "--input", str(store_dir / "cmp.json"), "--out", str(store_dir / "out")]) == 0
    written = json.loads((store_dir / "out" / "cmp-1.comparison.json").read_text())
    assert written["collection_sha256"]["cfg-a"] and written["input_sha256"]
    assert cc.main(["compare", "--input", str(store_dir / "cmp.json"), "--out", str(store_dir / "out")]) == 2  # kept


# CLI guards ----------------------------------------------------------------------------------------------------

def test_cli_refuses_files_inside_the_checkout(tmp_path, capsys):
    inside = pilot.checkout_root() / "backend" / "pyproject.toml"
    assert cc.main(["compare", "--input", str(inside), "--out", str(tmp_path / "o")]) == 2
    assert "inside_repository" in capsys.readouterr().err
    assert cc.main(["compare", "--input", str(tmp_path / "c.json"), "--out", str(pilot.checkout_root())]) == 2
    assert cc.main(["collect", "--spec", str(inside), "--out", str(tmp_path / "o")]) == 2
    assert "inside_repository" in capsys.readouterr().err


def test_cli_reports_invalid_fields_without_values(tmp_path, capsys):
    f = tmp_path / "in.json"
    f.write_text(json.dumps({"comparison_ref": "cmp-1", "cases": "secret-value"}))
    assert cc.main(["compare", "--input", str(f), "--out", str(tmp_path / "o")]) == 2
    err = capsys.readouterr().err
    assert "invalid input fields" in err and "secret-value" not in err


def test_harness_never_writes_or_requests_a_model_review():
    src = Path(cc.__file__).read_text()
    assert "/review" not in src and ".post(" not in src


def test_subject_digests_are_keyed_with_the_operator_record_key(env, tmp_path):
    """L4: subject digests are HMACs under an operator key (not a plain SHA-256 anyone can test guesses against);
    a comparison refuses collections made under another key and keys that are too short."""
    import hashlib

    digest = cc.subject_hash("subj-a", KEY)
    assert digest != cc.subject_hash("subj-a", bytes(32)) and len(digest) >= 32
    assert hashlib.sha256(b"subj-a").hexdigest()[:16] not in digest
    rec = cc.collect(cc.collect_api(env.c, env.h["user-a"]), spec(env, tmp_path))
    assert rec["record_key_id"] == cc.key_id(KEY) and KEY.hex() not in json.dumps(rec)
    other = {**collection("cfg-a", {"job-1": []}), "record_key_id": cc.key_id(bytes(32))}
    with pytest.raises(pilot.HarnessError, match="record_key_mismatch"):
        cc.compare(inp([case(1, "held_out", "fam-x")]), {"cfg-a": other}, key=KEY)
    short = tmp_path / "short.key"
    short.write_bytes(b"k" * 16)
    with pytest.raises(pilot.HarnessError, match="record_key_too_short"):
        cc.record_key(short)
