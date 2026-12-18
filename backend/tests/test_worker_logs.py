"""Worker logs carry event names, whitelisted counts and codes only: never payloads (01D)."""

import logging

from _worker_support import KIND, Clock, job, make_db, queued_job, settings, window

from argus.worker import Runner, Worker
from argus.worker.logs import REDACTED, event, log

PAYLOAD = "inert record text 7f3a"  # stands in for event content


def _all_text(records) -> str:
    return "\n".join(f"{r.getMessage()} {vars(r)}" for r in records)


def test_runner_exception_and_extra_fields_do_not_leak_payload(tmp_path, caplog):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)

    def run(ctx):
        ctx.commit_window(window(0), {"rows": 3})
        ctx.log("runner.progress", windows=1, payload=PAYLOAD, query=PAYLOAD, error_code=PAYLOAD)
        raise ValueError(f"could not parse {PAYLOAD}")

    caplog.set_level(logging.DEBUG, logger="argus.worker")
    w = Worker(s, db, runners={KIND: Runner(run=run)}, clock=Clock())
    w.startup()
    w.run_once()

    assert PAYLOAD not in caplog.text and PAYLOAD not in _all_text(caplog.records)
    assert all(r.exc_info is None and r.exc_text is None for r in caplog.records)
    progress = next(r for r in caplog.records if r.msg == "runner.progress")
    assert progress.windows == 1 and progress.error_code == REDACTED and not hasattr(progress, "payload")
    error = next(r for r in caplog.records if r.msg == "job.runner_error")
    assert error.error_type == "ValueError" and error.job_id == job_id
    finished = next(r for r in caplog.records if r.msg == "job.finished")
    assert (finished.state, finished.error_code, finished.windows) == ("failed", "runner_error", 1)
    assert PAYLOAD not in (job(db, job_id)["reason"] or "")


def test_direct_logger_use_is_sanitized(caplog):
    caplog.set_level(logging.DEBUG, logger="argus.worker")
    try:
        raise RuntimeError(PAYLOAD)
    except RuntimeError:
        log.exception("failed on %s", PAYLOAD, extra={"job_id": f"job {PAYLOAD}", "body": PAYLOAD})
    event("Free text with " + PAYLOAD, count=2)
    assert PAYLOAD not in caplog.text and PAYLOAD not in _all_text(caplog.records)
    first, second = caplog.records
    assert first.getMessage() == "invalid_event" and first.error_type == "RuntimeError"
    assert first.job_id == REDACTED and not hasattr(first, "body")
    assert second.getMessage() == "invalid_event" and second.count == 2
