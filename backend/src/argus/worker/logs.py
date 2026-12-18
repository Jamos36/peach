"""Payload-safe worker logging.

Every record from the `argus.worker` logger passes `SafeFields` before any handler sees it:
- the message must be a fixed event name (`job.finished`); format arguments are dropped;
- only whitelisted structured fields survive, and only as numbers, booleans or short opaque tokens;
- exceptions are reduced to their type name (`error_type`): messages and tracebacks can quote record content.

Use `event("job.finished", job_id=..., state=...)`; never log through another logger from worker code.

`configure_logging()` (called by the app factory and `python -m argus.worker`) sends every `argus.*` record at INFO
and above to stderr through `SafeFormatter`: the message, then only whitelisted fields as `key=value` (unsafe values
`redacted`); exceptions appear as `error_type` only, never their message or traceback.
"""

import logging
import re

ALLOWED_FIELDS = frozenset({
    "worker_id", "job_id", "kind", "state", "attempt", "windows", "windows_total", "count", "bytes",
    "limit_bytes", "duration_ms", "error_code", "error_type", "recovered", "removed", "skipped",
    "rule_id", "code", "revisions",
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


class SafeFormatter(logging.Formatter):
    """`<time> <LEVEL> <logger> <message> key=value ...` with whitelisted fields only; no exception text."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        fields = {k: v for k, v in vars(record).items() if k in ALLOWED_FIELDS}
        if record.exc_info and "error_type" not in fields:
            exc = record.exc_info[1]
            fields["error_type"] = type(exc).__name__ if exc is not None else REDACTED
        record.message = record.getMessage()
        record.asctime = self.formatTime(record)
        line = self.formatMessage(record)
        return " ".join([line] + [f"{k}={v if _safe(v) else REDACTED}" for k, v in sorted(fields.items())])


def configure_logging(level: int = logging.INFO) -> None:
    """Send `argus.*` records to stderr through SafeFormatter (idempotent). Other loggers are left alone."""
    root = logging.getLogger("argus")
    if not any(getattr(h, "argus_safe", False) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.argus_safe = True
        handler.setFormatter(SafeFormatter())
        root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)


def event(name: str, level: int = logging.INFO, **fields: object) -> None:
    """Log a fixed event name with whitelisted fields (others are dropped, unsafe values redacted)."""
    log.log(level, name, extra={k: v for k, v in fields.items() if k in ALLOWED_FIELDS})
