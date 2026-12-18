"""Manual alerts (15A): analyst-raised from selected evidence of a run or from a kept finding.

Publication policy: discovery never raises an alert by itself; the only creation path is `create_manual`, called
by the explicit analyst POST /alerts. An alert is a local test-mode draft unless production is authorized for the
deployment (Settings.alerts_production_enabled, an owner decision, off by default), the source run is not a
test run and the analyst explicitly asked for production. A request for production that fails any condition is
refused, never silently downgraded. Test-mode alerts never reach a publisher; production alerts go to the
deployment's `AlertPublisher` (only a local no-op exists: no external publisher is configured anywhere).

Stored: references (EventRefs, finding id and version, subject token, period) and analyst text (reason, notes).
Evidence is re-read live through the run's evidence lookup. Every change is audited (metadata only).
"""

from .publish import AlertPublisher, LocalOnlyPublisher, publish
from .store import (
    CLOSED,
    STATUSES,
    TRANSITIONS,
    AlertError,
    AlertView,
    NoteView,
    add_note,
    assign,
    command_block,
    create_manual,
    get,
    list_for_user,
    production_block,
    reviewers,
    set_status,
)

__all__ = ["CLOSED", "STATUSES", "TRANSITIONS", "AlertError", "AlertPublisher", "AlertView", "LocalOnlyPublisher",
           "NoteView", "add_note", "assign", "command_block", "create_manual", "get", "list_for_user",
           "production_block", "publish", "reviewers", "set_status"]
