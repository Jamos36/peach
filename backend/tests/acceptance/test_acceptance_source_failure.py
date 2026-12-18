"""21A acceptance: source failure in the middle of a window.

The real file-export adapter delivers two pages of one day (one row per page) and then the stream breaks. That
window is a failed gap (never a partial or zero count), the run ends partial, reconciliation classifies the
omitted subject-days as `source_failure` against an identical clean run, and nothing derived (deviations,
candidates, summaries) treats the failed day as observed. A resume after the source recovers reads only that
day and the run then matches the clean run exactly.

Structural fixtures only (see _acceptance_world)."""

import pytest
from _acceptance_world import DAYS, SPIKE, SUBJECTS, at, build, expected

pytestmark = pytest.mark.acceptance

A = SUBJECTS[:2]
BROKEN = SPIKE[0]  # the spike day: a failure there must not hide or invent the candidate
BROKEN_DAY = at(BROKEN).date().isoformat()


def _flow(tmp_path):
    w = build(tmp_path, page_rows=1)
    case = w.case("user-a")
    scope = w.scope("user-a", case)
    clean = w.launch("user-a", case, scope)[0]
    assert w.run(clean)["state"] == "complete"

    job = w.launch("user-a", case, scope)[0]
    w.flaky.break_after_pages = {at(BROKEN).date(): 2}
    row = w.run(job)
    assert row["state"] == "partial" and row["reason"].startswith("1 windows failed and not committed")
    assert row["windows_committed"] == DAYS - 1

    tl = {d["day"]: d for d in w.get(f"/investigations/{job}/timeline", "user-a")["days"]}
    assert (tl[BROKEN_DAY]["state"], tl[BROKEN_DAY]["events"]) == ("not_committed", None)  # not 2, not 0
    assert all(d["events"] == expected(A, i) for i, d in enumerate(tl.values()) if d["day"] != BROKEN_DAY)
    days = w.get(f"/investigations/{job}/subjects/days", "user-a", subject_ref="subj-a")["windows"]
    assert [(x["state"], x["events"]) for x in days if x["start"][:10] == BROKEN_DAY] == [("not_committed", None)]
    with w.db.transaction() as conn:
        gaps = [tuple(r) for r in conn.execute(
            "SELECT window_start, cause, code FROM window_gaps WHERE job_id = ?", (job,))]
    assert gaps == [(at(BROKEN).isoformat(timespec="microseconds"), "failed", "SourceDown")]

    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert rec["needs_acknowledgement"] is True
    assert (rec["omitted_subject_days"], rec["sources"][0]["omitted_by_cause"]) == (2, {"source_failure": 2})
    assert [(p["start"][:10], p["cause"], p["code"], p["subject_refs"]) for p in rec["omitted_periods"]] == [
        (BROKEN_DAY, "source_failure", "SourceDown", list(A))]
    cmp = w.get("/reconciliation/compare", "user-a", a=clean, b=job)
    assert (cmp["matched"], cmp["by_cause"]) == (2 * DAYS - 2, {"source_failure": 2})

    # Nothing derived treats the failed day as observed.
    devs = w.get(f"/investigations/{job}/deviations", "user-a", limit=500)["deviations"]
    assert not [d for d in devs if d["period"]["start"][:10] == BROKEN_DAY and d["label"] == "scored"]
    cands = w.get(f"/investigations/{job}/candidates", "user-a")["candidates"]
    assert BROKEN_DAY not in {c["candidate"]["period"]["start"][:10] for c in cands}
    daily = w.get(f"/investigations/{job}/summaries", "user-a", level="daily", subject="subj-a")["summaries"]
    (broken,) = [s for s in daily if s["period"]["start"][:10] == BROKEN_DAY]
    assert broken["events"] is None and broken["complete"] is False

    w.flaky.break_after_pages = {}
    before = w.flaky.calls["stream_pages"]
    w.resume("user-a", job)
    assert w.run(job)["state"] == "complete"
    assert w.flaky.calls["stream_pages"] - before == 1  # only the failed day is read again
    cmp = w.get("/reconciliation/compare", "user-a", a=clean, b=job)
    assert (cmp["matched"], cmp["differences_total"], cmp["by_cause"]) == (2 * DAYS, 0, {})
    # Every day's events value is the observed count, never an invented zero, and no earlier attempt's day is
    # lost: per-window features are durable for the job (21A-D1 fixed), so nothing is excluded after the resume.
    devs = w.get(f"/investigations/{job}/deviations", "user-a", feature="events", limit=500)["deviations"]
    day = {at(i).date().isoformat(): i for i in range(DAYS)}
    wrong = [d for d in devs if d["value"] != expected((d["subject_ref"],), day[d["period"]["start"][:10]])]
    assert devs and wrong == []
    assert not [d for d in devs if d["label"] == "excluded_gap"]
    w.resumed_job, w.clean_job = job, clean
    return w


@pytest.fixture(scope="module")
def resumed(tmp_path_factory):
    return _flow(tmp_path_factory.mktemp("source-failure"))


def test_stream_breaking_mid_window_is_a_failed_gap_and_resumes_to_parity(resumed):
    w = resumed
    assert w.job(w.resumed_job)["state"] == "complete"


def test_analytics_after_resume_match_a_clean_run(resumed):
    w = resumed
    clean = w.get(f"/investigations/{w.clean_job}/candidates", "user-a")["candidates"]
    again = w.get(f"/investigations/{w.resumed_job}/candidates", "user-a")["candidates"]
    assert clean and [c["candidate"]["period"] for c in again] == [c["candidate"]["period"] for c in clean]
