"""Separately authorized evidence preservation (17A).

Explicit preservation is separate from routine caching: nothing here runs on its own. An analyst who is a member of
the case requests preservation of one event reference cited by a finding or alert of the case, with a reason. A
different principal holding `evidence.preserve.authorize` (an approver; D-013) authorizes or refuses it. On
authorization the API reads the record again through the run's evidence lookup under the requester's case access
and run scope, and `preserve` stores a minimal excerpt in `retained_evidence`:

- selected normalized fields only (time, precision, subject and device tokens, action, resource, outcome, process
  name), stripped of control and format characters, then secret-redacted (`argus.inference.redact.redact_secrets`)
  and capped at FIELD_MAX_CHARS; the whole canonical body is refused over MAX_EXCERPT_BYTES;
- integrity metadata: source id, raw locator, source event id, mapping version, retrieved_at, requester,
  authorizer, case, request id and reason, all inside the hashed body; `sha256` covers the canonical JSON
  (sorted keys, compact separators, UTF-8), so any later change to the stored body is detected by `verify`.

The excerpt expires under the site retention policy for `retained_evidence` (none set: kept until deleted).
"""

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Literal

from pydantic import TypeAdapter

from argus.contracts import Contract, EventRef, UtcDatetime
from argus.db import now_utc, retention_expiry, ts
from argus.inference.redact import redact_secrets

EXCERPT_KIND = "excerpt/1"
FIELD_MAX_CHARS = 512
MAX_EXCERPT_BYTES = 8192
_REF = TypeAdapter(EventRef)

RequestState = Literal["pending", "authorizing", "preserved", "refused", "failed", "withdrawn"]
CLAIM_TIMEOUT = timedelta(minutes=15)  # a claim left by a crashed process may be taken again after this


class PreservationRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class ExcerptFields(Contract):
    """The selected normalized fields of one record. Inert text; never rendered as markup or executed."""

    timestamp: UtcDatetime
    original_offset_minutes: int | None = None
    precision: str
    subject_ref: str | None = None
    device_ref: str | None = None
    action: str | None = None
    resource: str | None = None
    outcome: str | None = None
    process_name: str | None = None


class PreservedExcerpt(Contract):
    """retained_evidence.ref_json of a preserved excerpt: exactly the bytes its sha256 covers."""

    kind: Literal["excerpt/1"] = EXCERPT_KIND
    case_id: str
    job_id: str
    run_id: str
    request_id: str
    ref: EventRef
    mapping_version: str
    retrieved_at: UtcDatetime
    requested_by: str
    authorized_by: str
    reason: str
    fields: ExcerptFields
    redacted_fields: tuple[str, ...] = ()  # fields whose text changed (secrets, control characters, length cap)


class RequestView(Contract):
    request_id: str
    case_id: str
    job_id: str
    ref: EventRef
    finding_id: str | None = None
    alert_id: str | None = None
    reason: str
    requested_by: str
    requested_by_name: str
    requested_at: UtcDatetime
    state: RequestState
    decided_by: str | None = None
    decided_by_name: str | None = None
    decided_at: UtcDatetime | None = None
    decision_note: str | None = None
    failure_code: str | None = None
    evidence_id: str | None = None


class IntegrityCheck(Contract):
    evidence_id: str
    stored_sha256: str | None
    computed_sha256: str
    canonical: bool  # the stored body is in canonical form
    intact: bool


def ref_key(ref: EventRef) -> str:
    return json.dumps(ref.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def canonical_text(data: object) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    text = redact_secrets(value)  # control/format characters stripped before redaction
    return text[:FIELD_MAX_CHARS] + " [truncated]" if len(text) > FIELD_MAX_CHARS else text


def excerpt_fields(raw: dict[str, object]) -> tuple[ExcerptFields, tuple[str, ...]]:
    """Bounded, secret-redacted selection from a looked-up event row. Returns the fields and the names changed."""
    texts = ("subject_ref", "device_ref", "action", "resource", "outcome", "process_name")
    cleaned = {k: _clean(raw.get(k)) for k in texts}
    changed = tuple(k for k in texts if cleaned[k] != raw.get(k))
    return ExcerptFields(timestamp=raw["timestamp"], original_offset_minutes=raw.get("original_offset_minutes"),
                         precision=str(raw["precision"]), **cleaned), changed


def _view(row: sqlite3.Row, names: dict[str, str]) -> RequestView:
    return RequestView(request_id=row["id"], case_id=row["case_id"], job_id=row["job_id"],
                       ref=_REF.validate_json(row["ref_json"]), finding_id=row["finding_id"], alert_id=row["alert_id"],
                       reason=row["reason"], requested_by=row["requested_by"],
                       requested_by_name=names.get(row["requested_by"], row["requested_by"]),
                       requested_at=row["requested_at"], state=row["state"], decided_by=row["decided_by"],
                       decided_by_name=names.get(row["decided_by"]) if row["decided_by"] else None,
                       decided_at=row["decided_at"], decision_note=row["decision_note"],
                       failure_code=row["failure_code"], evidence_id=row["evidence_id"])


def _names(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT id, username FROM users").fetchall())


def get_request(conn: sqlite3.Connection, request_id: str) -> RequestView | None:
    row = conn.execute("SELECT * FROM preservation_requests WHERE id = ?", (request_id,)).fetchone()
    return _view(row, _names(conn)) if row else None


def list_requests(conn: sqlite3.Connection, *, case_id: str | None = None, state: str | None = None,
                  exclude_requester: str | None = None) -> list[RequestView]:
    names = _names(conn)
    rows = conn.execute("SELECT * FROM preservation_requests WHERE (? IS NULL OR case_id = ?) AND "
                        "(? IS NULL OR state = ?) AND (? IS NULL OR requested_by <> ?) ORDER BY requested_at, id",
                        (case_id, case_id, state, state, exclude_requester, exclude_requester)).fetchall()
    return [_view(r, names) for r in rows]


def request(conn: sqlite3.Connection, *, case_id: str, job_id: str, ref: EventRef, reason: str, requester: str,
            finding_id: str | None, alert_id: str | None) -> RequestView:
    """Record a pending request. The caller has checked membership, the open case and that a finding or alert of
    the case on this job cites the reference."""
    if not reason.strip():
        raise PreservationRefused(422, "reason_required", "a preservation request needs a reason")
    key = ref_key(ref)
    if conn.execute("SELECT 1 FROM preservation_requests WHERE case_id = ? AND job_id = ? AND ref_key = ? AND "
                    "state IN ('pending', 'authorizing', 'preserved')", (case_id, job_id, key)).fetchone():
        raise PreservationRefused(409, "already_requested", "this reference already has a pending request or a "
                                                            "preserved excerpt in the case")
    rid = f"prq-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO preservation_requests (id, case_id, job_id, ref_json, ref_key, finding_id, alert_id, "
                 "reason, requested_by, requested_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                 (rid, case_id, job_id, ref.model_dump_json(), key, finding_id, alert_id, reason.strip(), requester,
                  ts(now_utc())))
    return get_request(conn, rid)


def _pending(conn: sqlite3.Connection, request_id: str) -> RequestView:
    req = get_request(conn, request_id)
    if req is None:
        raise PreservationRefused(404, "not_found", "not found")
    if req.state != "pending":
        raise PreservationRefused(409, "not_pending", "the request was already decided")
    return req


def check_decider(conn: sqlite3.Connection, request_id: str, decider: str) -> RequestView:
    req = _pending(conn, request_id)
    if req.requested_by == decider:
        raise PreservationRefused(403, "self_approval", "a request cannot be decided by its requester")
    return req


def claim(conn: sqlite3.Connection, request_id: str, decider: str, now: datetime | None = None) -> str:
    """Take a pending request for authorization in one conditional update (state 'authorizing', decided_by the
    approver). Returns the claim token to pass to `decide`. Raises not_pending when another decision or claim got
    there first. A claim older than CLAIM_TIMEOUT (its process died) may be taken again; the earlier holder's
    `decide` then fails and its transaction, including any excerpt, rolls back."""
    now = now or now_utc()
    token = ts(now)
    cur = conn.execute("UPDATE preservation_requests SET state = 'authorizing', decided_by = ?, decided_at = ? "
                       "WHERE id = ? AND (state = 'pending' OR (state = 'authorizing' AND decided_at < ?))",
                       (decider, token, request_id, ts(now - CLAIM_TIMEOUT)))
    if cur.rowcount != 1:
        raise PreservationRefused(409, "not_pending", "the request was already decided")
    return token


def decide(conn: sqlite3.Connection, request_id: str, decider: str, state: RequestState, *, note: str | None = None,
           failure_code: str | None = None, evidence_id: str | None = None, claim: str | None = None) -> RequestView:
    """Record the decision. Without `claim` the request must still be pending; with it, still held by this claim.
    Raises not_pending otherwise (a concurrent decision won), so the caller's transaction rolls back."""
    held = "state = 'authorizing' AND decided_by = ? AND decided_at = ?" if claim else "state = 'pending'"
    cur = conn.execute("UPDATE preservation_requests SET state = ?, decided_by = ?, decided_at = ?, decision_note = ?, "
                       f"failure_code = ?, evidence_id = ? WHERE id = ? AND {held}",
                       (state, decider, ts(now_utc()), (note or "").strip() or None, failure_code, evidence_id,
                        request_id, *((decider, claim) if claim else ())))
    if cur.rowcount != 1:
        raise PreservationRefused(409, "not_pending", "the request was already decided")
    return get_request(conn, request_id)


def withdraw(conn: sqlite3.Connection, request_id: str, actor: str) -> RequestView:
    req = _pending(conn, request_id)
    if req.requested_by != actor:
        raise PreservationRefused(403, "requester_only", "only the requester can withdraw a request")
    return decide(conn, request_id, actor, "withdrawn")


def preserve(conn: sqlite3.Connection, req: RequestView, *, run_id: str, event: dict[str, object], authorizer: str,
             retention_days: int | None = None, now: datetime | None = None) -> str:
    """Store the bounded, redacted excerpt with its integrity hash. Returns the retained_evidence id."""
    now = now or now_utc()
    fields, changed = excerpt_fields(event)
    body = PreservedExcerpt(case_id=req.case_id, job_id=req.job_id, run_id=run_id, request_id=req.request_id,
                            ref=req.ref, mapping_version=str(event["mapping_version"]), retrieved_at=now,
                            requested_by=req.requested_by, authorized_by=authorizer, reason=req.reason, fields=fields,
                            redacted_fields=changed)
    text = canonical_text(body.model_dump(mode="json"))
    if len(text.encode("utf-8")) > MAX_EXCERPT_BYTES:
        raise PreservationRefused(422, "excerpt_too_large", "the excerpt exceeds the preservation bound")
    eid = f"ret-{uuid.uuid4().hex[:20]}"
    expires = ts(now + timedelta(days=retention_days)) if retention_days else retention_expiry(conn, "retained_evidence", now)
    conn.execute("INSERT INTO retained_evidence (id, case_id, ref_json, retained_by, reason, retained_at, expires_at, "
                 "sha256, authorized_by, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (eid, req.case_id, text, req.requested_by, req.reason, ts(now), expires, digest(text), authorizer,
                  req.request_id))
    return eid


def verify(row: sqlite3.Row) -> IntegrityCheck:
    """Recompute the hash of a retained_evidence body (excerpts and retained summaries alike)."""
    text = row["ref_json"]
    computed = digest(text)
    try:
        canonical = canonical_text(json.loads(text)) == text
    except ValueError:
        canonical = False
    return IntegrityCheck(evidence_id=row["id"], stored_sha256=row["sha256"], computed_sha256=computed,
                          canonical=canonical, intact=canonical and row["sha256"] == computed)


def body_kind(row: sqlite3.Row) -> str:
    try:
        data = json.loads(row["ref_json"])
    except ValueError:
        return "unknown"
    return data.get("kind", "unknown") if isinstance(data, dict) else "unknown"


def live_excerpts(conn: sqlite3.Connection, case_id: str, now: datetime | None = None) -> dict[tuple[str, str], str]:
    """(job_id, ref_key) -> evidence id of each unexpired preserved excerpt of the case."""
    out = {}
    for r in conn.execute("SELECT id, ref_json FROM retained_evidence WHERE case_id = ? AND request_id IS NOT NULL "
                          "AND (expires_at IS NULL OR expires_at > ?) ORDER BY retained_at",
                          (case_id, ts(now or now_utc()))):
        try:
            body = PreservedExcerpt.model_validate_json(r["ref_json"])
        except ValueError:
            continue  # tampered or foreign body: shown through verify, never as a resolved reference
        out[(body.job_id, ref_key(body.ref))] = r["id"]
    return out
