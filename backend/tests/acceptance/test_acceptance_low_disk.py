"""21A acceptance: low disk.

A scratch quota too small for the run (test value): the job pauses with `scratch_quota_exceeded` and a measured
reason, keeps its committed windows (checkpoint preserved), leaves no scratch behind and reports truthful status.
The operator raises the quota and restarts the app; the analyst resumes; the run completes reading only the
windows that were not committed, with the same counts as the export. A second case: the scratch volume as a whole
is nearly full (total limit) and the job pauses before reading anything.

Structural fixtures only (see _acceptance_world)."""

import pytest
from _acceptance_world import DAYS, SUBJECTS, build, expected

pytestmark = pytest.mark.acceptance

A = SUBJECTS[:2]
# Test value: the staged export fits; the per-day feature files of the 8 windows do not (measured ~8 kB/window
# with these fixtures). The assertions below hold for any quota that admits at least one window and not all.
TIGHT = 30_000


def test_scratch_quota_pauses_with_checkpoint_and_resume_after_raise_completes(tmp_path):
    w = build(tmp_path, scratch_quota_bytes=TIGHT)
    case = w.case("user-a")
    job = w.launch("user-a", case, w.scope("user-a", case))[0]
    row = w.run(job)
    committed = row["windows_committed"]
    assert (row["state"], row["error_code"]) == ("paused", "scratch_quota_exceeded")
    assert 0 < committed < DAYS, "TIGHT must admit at least one window and not all of them"
    assert f"job limit {TIGHT} bytes" in row["reason"] and f"{committed} of {DAYS} windows committed" in row["reason"]
    assert row["lease_owner"] is None and not (w.settings.scratch_dir / row["run_id"]).exists()
    progress = w.get(f"/investigations/{job}/progress", "user-a")
    assert (progress["state"], progress["error_code"], progress["windows_committed"], progress["windows_total"]) == (
        "paused", "scratch_quota_exceeded", committed, DAYS)
    cov = w.get(f"/investigations/{job}/coverage", "user-a")["windows"]
    assert [x["events"] for x in cov] == [expected(A, d) for d in range(committed)] + [None] * (DAYS - committed)
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert rec["needs_acknowledgement"] is True and rec["omitted_subject_days"] == 2 * (DAYS - committed)

    # A resume on the same quota pauses again without losing or repeating anything.
    w.resume("user-a", job)
    again = w.run(job)
    assert (again["state"], again["error_code"]) == ("paused", "scratch_quota_exceeded")
    assert again["windows_committed"] >= committed

    w.restart(scratch_quota_bytes=2_000_000)  # operator raises the quota and restarts
    reads = w.flaky.calls["stream_pages"]
    left = DAYS - again["windows_committed"]
    w.resume("user-a", job)
    row = w.run(job)
    assert (row["state"], row["windows_committed"], row["error_code"]) == ("complete", DAYS, None)
    assert w.flaky.calls["stream_pages"] - reads == left  # committed windows are not read again
    cov = w.get(f"/investigations/{job}/coverage", "user-a")["windows"]
    assert [(x["state"], x["events"]) for x in cov] == [("examined", expected(A, d)) for d in range(DAYS)]
    assert w.count("SELECT count(*) FROM checkpoints WHERE job_id = ?", job) == DAYS
    rec = w.get(f"/investigations/{job}/reconciliation", "user-a")
    assert (rec["omitted_subject_days"], rec["needs_acknowledgement"]) == (0, False)
    assert w.count("SELECT count(*) FROM audit WHERE action = 'job.claim' AND object_id = ?", job) == 3


def test_full_scratch_volume_pauses_before_reading(tmp_path):
    w = build(tmp_path)
    w.restart(scratch_total_bytes=4_000)
    other = w.settings.scratch_dir / "unrelated"
    other.mkdir(parents=True)
    (other / "f").write_bytes(b"x" * 3_900)  # another occupant leaves no room for the staged export
    case = w.case("user-a")
    job = w.launch("user-a", case, w.scope("user-a", case))[0]
    row = w.run(job)
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("paused", "scratch_quota_exceeded", 0)
    assert "total limit 4000 bytes" in row["reason"]
    assert w.flaky.calls.get("stream_pages", 0) == 0 and (other / "f").exists()  # nothing else was removed
