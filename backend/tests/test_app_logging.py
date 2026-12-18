"""21B: the app factory (and `python -m argus.worker`) configure the `argus.*` loggers so INFO events reach the
container log with their whitelisted fields only; messages of exceptions, tracebacks and other extra fields never
appear. Structural fixtures only."""

import io
import logging

import pytest

from argus.app import create_app
from argus.settings import Settings
from argus.worker.logs import configure_logging, event

PAYLOAD = "inert record text 7f3a"  # stands in for event content


@pytest.fixture
def stream(tmp_path):
    create_app(Settings(state_dir=tmp_path / "state", worker_in_process=False))
    handlers = [h for h in logging.getLogger("argus").handlers if getattr(h, "argus_safe", False)]
    assert len(handlers) == 1  # configured once, however many apps are built
    buf = io.StringIO()
    old = handlers[0].setStream(buf)
    yield buf
    handlers[0].setStream(old)


def test_info_events_reach_the_log_with_whitelisted_fields(stream):
    event("job.finished", job_id="job-1", state="complete", windows=3, payload=PAYLOAD)
    line = stream.getvalue().strip().splitlines()[-1]
    assert " INFO argus.worker job.finished " in line
    assert "job_id=job-1" in line and "state=complete" in line and "windows=3" in line
    assert PAYLOAD not in stream.getvalue() and "payload" not in line


def test_warnings_keep_fields_and_drop_payload_from_any_argus_logger(stream):
    log = logging.getLogger("argus.perf.recorder")
    try:
        raise RuntimeError(PAYLOAD)
    except RuntimeError as e:
        log.warning("perf.flush_failed", exc_info=True,
                    extra={"job_id": "job-1", "error_type": type(e).__name__, "body": PAYLOAD, "count": PAYLOAD})
    out = stream.getvalue()
    assert " WARNING argus.perf.recorder perf.flush_failed " in out
    assert "job_id=job-1" in out and "error_type=RuntimeError" in out and "count=redacted" in out
    assert PAYLOAD not in out and "Traceback" not in out and "body" not in out


def test_configuring_twice_keeps_one_handler():
    configure_logging()
    configure_logging()
    assert len([h for h in logging.getLogger("argus").handlers if getattr(h, "argus_safe", False)]) == 1
    assert logging.getLogger("argus").getEffectiveLevel() <= logging.INFO
