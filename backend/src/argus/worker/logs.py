"""Payload-safe worker logging.

Every record from the `argus.worker` logger passes `SafeFields` before any handler sees it:
- the message must be a fixed event name (`job.finished`); format arguments are dropped;
- only whitelisted structured fields survive, and only as numbers, booleans or short opaque tokens;
- exceptions are reduced to their type name (`error_type`): messages and tracebacks can quote record content.

Use `event("job.finished", job_id=..., state=...)`; never log through another logger from worker code.
"""

import logging
import re

ALLOWED_FIELDS = frozenset({
    "worker_id", "job_id", "kind", "state", "attempt", "windows", "windows_total", "count", "bytes",
    "limit_bytes", "duration_ms", "error_code", "error_type", "recovered", "removed", "skipped",
})
_EVENT = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{0,128}$")
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}
REDACTED = "redacted"


def _safe(value: object) -> bool:
    if value is None or isinstance(value, (bool, int, float)):
        return True
    return isinstance(value, str) and _TOKEN.match(value) is not None


class SafeFields(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.msg, str) or not _EVENT.match(record.msg):
            record.msg = "invalid_event"
        record.args = ()
        if record.exc_info:
            exc = record.exc_info[1]
            record.error_type = type(exc).__name__ if exc is not None else REDACTED
        record.exc_info = record.exc_text = record.stack_info = None
        for key in [k for k in vars(record) if k not in _STANDARD]:
            if key not in ALLOWED_FIELDS:
                delattr(record, key)
            elif not _safe(getattr(record, key)):
                setattr(record, key, REDACTED)
        return True


log = logging.getLogger("argus.worker")
log.addFilter(SafeFields())


def event(name: str, level: int = logging.INFO, **fields: object) -> None:
    """Log a fixed event name with whitelisted fields (others are dropped, unsafe values redacted)."""
    log.log(level, name, extra={k: v for k, v in fields.items() if k in ALLOWED_FIELDS})
