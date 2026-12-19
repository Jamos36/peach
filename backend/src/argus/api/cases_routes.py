"""Case management, expiring references and separately authorized evidence preservation (17A).

    GET  /cases/{case_id}                                detail: owner, members, outcome, history, notes
    GET  /cases/{case_id}/member-candidates              accounts the owner may add (analysts, alert reviewers)
    POST /cases/{case_id}/members            {user_id}   owner adds a member
    DELETE /cases/{case_id}/members/{user_id}            owner removes a member (access ends with the next request)
    POST /cases/{case_id}/owner              {user_id}   owner transfers ownership to a member analyst
    POST /cases/{case_id}/outcome            {outcome, note}   owner closes the case
    POST /cases/{case_id}/reopen             {reason}    owner reopens it (audited, reason kept in the history)
    POST /cases/{case_id}/notes              {text, corrects}  dated, append-only notes
    GET  /cases/{case_id}/references                     every event reference of the case's findings and alerts
                                                         with its state: live, preserved or unresolved
    GET  /cases/{case_id}/preserved                      retained evidence of the case with integrity metadata
    GET  /evidence/{evidence_id}                         one retained item; POST .../verify recomputes its hash
    POST /cases/{case_id}/preservation-requests          analyst requests preservation of one cited reference
    GET  /cases/{case_id}/preservation-requests
    GET  /preservation-requests/pending                  approvers: requests they did not make (metadata only)
    POST /preservation-requests/{id}/authorize|refuse    approver decision (self-approval refused)
    POST /preservation-requests/{id}/withdraw            requester withdraws a pending request
    GET  /admin/cases, POST /admin/cases/{case_id}/owner admin assigns an owner without case content

Reference states: `live` (the run's evidence lookup found the record now), `preserved` (an authorized excerpt
exists; shown with its hash and a verify action) and `unresolved` (expired, unavailable, refused or not found:
the reference is kept, its content is not). Every case-bound read checks membership per request.
"""

import json
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field, TypeAdapter

from argus.auth import Conn, Principal, load_in_scope, principal_for_user, require
from argus.cases import is_member
from argus.cases import manage as cm
from argus.cases import preservation as pv
from argus.contracts import Contract, ErrorEnvelope, EventRef, RunPlan, UtcDatetime
from argus.db import audit, now_utc, ts
from argus.discovery import findings as finding_store

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("cases.read"))]
Writer = Annotated[Principal, Depends(require("cases.write"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]
Requester = Annotated[Principal, Depends(require("evidence.preserve.request"))]
Authorizer = Annotated[Principal, Depends(require("evidence.preserve.authorize"))]
Admin = Annotated[Principal, Depends(require("cases.assign_owner"))]

MAX_REFERENCE_PAGE = 50
_REFS = TypeAdapter(tuple[EventRef, ...])


class UserRef(Contract):
    user_id: str = Field(min_length=1, max_length=64)


class OutcomeChange(Contract):
    outcome: Literal["closed_substantiated", "closed_unsubstantiated", "closed_insufficient_evidence", "closed_other"]
    note: str | None = Field(default=None, max_length=2000)


class Reopen(Contract):
    reason: str = Field(min_length=1, max_length=2000)


class NewNote(Contract):
    text: str = Field(min_length=1, max_length=4000)
    corrects: int | None = None


class Candidate(Contract):
    user_id: str
    username: str
    roles: tuple[str, ...]


class CitedBy(Contract):
    findings: tuple[str, ...] = ()
    alerts: tuple[str, ...] = ()


class PreservedRef(Contract):
    evidence_id: str
    sha256: str | None
    retained_at: UtcDatetime
    expires_at: UtcDatetime | None = None


class ReferenceView(Contract):
    job_id: str
    ref: EventRef
    cited_by: CitedBy
    state: Literal["live", "preserved", "unresolved"]
    reason: str | None = None  # why unresolved: expired, run_data_expired, scope_expired, unavailable, ...
    live_until: UtcDatetime | None = None  # when the run's data or scope expires; None: no expiry set
    preserved: PreservedRef | None = None
    pending_request: str | None = None
    link: runs.SourceLink | None = None
    event: runs.EventRow | None = None  # read live for this response, never stored


class ReferencePage(Contract):
    case_id: str
    total: int
    offset: int
    items: tuple[ReferenceView, ...]


class RetainedView(Contract):
    evidence_id: str
    case_id: str
    kind: str  # excerpt/1 (preserved record excerpt) or summary/1 (retained 09B summary)
    sha256: str | None
    retained_by: str
    retained_by_name: str
    authorized_by: str | None = None
    authorized_by_name: str | None = None
    request_id: str | None = None
    reason: str
    retained_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    body: dict | None = None  # parsed stored body; inert data, never rendered as markup
    integrity: pv.IntegrityCheck


class NewPreservation(Contract):
    job_id: str = Field(min_length=1, max_length=64)
    ref: EventRef
    reason: str = Field(min_length=1, max_length=2000)


class Decision(Contract):
    note: str | None = Field(default=None, max_length=2000)


class Refusal(Contract):
    note: str = Field(min_length=1, max_length=2000)


def _api(e: cm.CaseRefused | pv.PreservationRefused) -> ApiError:
    return ApiError(e.status, e.code, e.message)


def _refused(conn: sqlite3.Connection, who: Principal, action: str, kind: str, object_id: str,
             e: cm.CaseRefused | pv.PreservationRefused) -> ApiError:
    audit(conn, who.user_id, action, kind, object_id, e.code)
    conn.commit()
    return _api(e)


# Case detail and membership ----------------------------------------------------------------------------------

@router.get("/cases/{case_id}")
def case_detail(case_id: str, conn: Conn, who: Reader) -> cm.CaseDetail:
    load_in_scope(conn, who, "case", case_id)
    return cm.detail(conn, case_id)


@router.get("/cases/{case_id}/member-candidates")
def member_candidates(case_id: str, conn: Conn, who: Writer) -> list[Candidate]:
    load_in_scope(conn, who, "case", case_id, action="case.members")
    rows = conn.execute(
        "SELECT u.id, u.username, group_concat(DISTINCT ur.role) AS roles FROM users u "
        "JOIN user_roles ur ON ur.user_id = u.id WHERE u.id NOT IN (SELECT user_id FROM case_members WHERE case_id = ?) "
        "AND u.id IN (SELECT ur2.user_id FROM user_roles ur2 JOIN role_permissions rp ON rp.role = ur2.role "
        "WHERE rp.permission IN ('cases.read', 'alerts.read')) GROUP BY u.id ORDER BY u.username", (case_id,))
    return [Candidate(user_id=r["id"], username=r["username"], roles=tuple(sorted(r["roles"].split(","))))
            for r in rows]


def _change(conn: sqlite3.Connection, who: Principal, case_id: str, action: str, fn, *args) -> cm.CaseDetail:
    load_in_scope(conn, who, "case", case_id, action=action)
    try:
        fn(conn, case_id, who.user_id, *args)
    except cm.CaseRefused as e:
        raise _refused(conn, who, action, "case", case_id, e) from None
    audit(conn, who.user_id, action, "case", case_id, "granted")
    return cm.detail(conn, case_id)


@router.post("/cases/{case_id}/members", status_code=201)
def add_member(case_id: str, body: UserRef, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.member_add", cm.add, body.user_id)


@router.delete("/cases/{case_id}/members/{user_id}")
def remove_member(case_id: str, user_id: str, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.member_remove", cm.remove, user_id)


@router.post("/cases/{case_id}/owner")
def transfer_owner(case_id: str, body: UserRef, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.owner", cm.set_owner, body.user_id)


@router.post("/cases/{case_id}/outcome")
def close_case(case_id: str, body: OutcomeChange, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.close", cm.close, body.outcome, body.note)


@router.post("/cases/{case_id}/reopen")
def reopen_case(case_id: str, body: Reopen, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.reopen", cm.reopen, body.reason)


@router.post("/cases/{case_id}/notes", status_code=201)
def add_note(case_id: str, body: NewNote, conn: Conn, who: Writer) -> cm.CaseDetail:
    return _change(conn, who, case_id, "case.note", cm.add_note, body.text, body.corrects)


# Admin owner assignment ------------------------------------------------------------------------------------

@router.get("/admin/cases")
def admin_cases(conn: Conn, _: Admin) -> list[cm.AdminCaseView]:
    """Owner metadata only (no titles, notes, findings or evidence), to reassign cases whose owner left."""
    return cm.admin_list(conn)


@router.post("/admin/cases/{case_id}/owner")
def admin_assign_owner(case_id: str, body: UserRef, conn: Conn, who: Admin) -> cm.AdminCaseView:
    try:
        cm.set_owner(conn, case_id, who.user_id, body.user_id, by_admin=True)
    except cm.CaseRefused as e:
        raise _refused(conn, who, "case.owner_assign", "case", case_id, e) from None
    audit(conn, who.user_id, "case.owner_assign", "case", case_id, "granted")
    return next(c for c in cm.admin_list(conn) if c.case_id == case_id)


# References --------------------------------------------------------------------------------------------------

def _citations(conn: sqlite3.Connection, case_id: str) -> dict[tuple[str, str], tuple[EventRef, CitedBy]]:
    """(job_id, ref key) -> reference and the latest findings and alerts of the case citing it, in first-cited
    order."""
    out: dict[tuple[str, str], tuple[EventRef, dict[str, list[str]]]] = {}

    def cite(job_id: str, ref: EventRef, kind: str, oid: str) -> None:
        _, by = out.setdefault((job_id, pv.ref_key(ref)), (ref, {"findings": [], "alerts": []}))
        if oid not in by[kind]:
            by[kind].append(oid)

    for f in finding_store.for_case(conn, case_id):
        for ref in f.finding.event_refs:
            cite(f.job_id, ref, "findings", f.finding.finding_id)
    # Read-only: alerts are written only through argus.alerts (publication boundary), never from here.
    for row in conn.execute("SELECT id, job_id, evidence_json FROM alerts WHERE case_id = ? ORDER BY created_at, id",
                            (case_id,)):
        for ref in _REFS.validate_json(row["evidence_json"]):
            cite(row["job_id"], ref, "alerts", row["id"])
    return {k: (ref, CitedBy(findings=tuple(by["findings"]), alerts=tuple(by["alerts"])))
            for k, (ref, by) in out.items()}


def _live_until(conn: sqlite3.Connection, job_id: str) -> str | None:
    row = conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
    scope = RunPlan.model_validate_json(row[0]).scope_ref
    limits = [conn.execute("SELECT max(expires_at) FROM checkpoints WHERE job_id = ?", (job_id,)).fetchone()[0],
              (conn.execute("SELECT valid_until FROM scopes WHERE id = ?", (scope,)).fetchone() or [None])[0]]
    known = [x for x in limits if x]
    return min(known) if known else None


def _lookup(request: Request, conn: sqlite3.Connection, who: Principal, job_id: str, ref: EventRef
            ) -> tuple[str, str | None, runs.SourceLink | None, runs.EventRow | None]:
    """(status, reason, link, event) of a live lookup; refusals and source failures are a status, not an error."""
    try:
        v = runs.evidence_lookup(job_id, request, conn, who, source=ref.source_id, locator=ref.raw_locator,
                                 event_id=ref.source_event_id)
    except ApiError as e:
        if e.status_code not in (403, 404, 424, 502):
            raise
        return ("unauthorized" if e.status_code in (403, 404) else "unavailable"), e.envelope.code, None, None
    return str(v.status), v.reason, v.link, v.event


@router.get("/cases/{case_id}/references")
def case_references(case_id: str, request: Request, conn: Conn, who: Evidence,
                    offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=MAX_REFERENCE_PAGE)] = 20) -> ReferencePage:
    """Each event reference of the case's findings (latest versions) and alerts. A preserved reference is shown
    from its excerpt without a source call; the others are looked up live through the run's evidence lookup. An
    expired run, expired scope or unavailable source leaves the reference unresolved, never silently dropped."""
    load_in_scope(conn, who, "case", case_id, action="case.references")
    cited = list(_citations(conn, case_id).items())
    excerpts = pv.live_excerpts(conn, case_id)
    pending = {(r.job_id, pv.ref_key(r.ref)): r.request_id
               for r in pv.list_requests(conn, case_id=case_id, state="pending")}
    items = []
    for (job_id, key), (ref, by) in cited[offset:offset + limit]:
        base = {"job_id": job_id, "ref": ref, "cited_by": by, "live_until": _live_until(conn, job_id),
                "pending_request": pending.get((job_id, key))}
        if eid := excerpts.get((job_id, key)):
            r = conn.execute("SELECT * FROM retained_evidence WHERE id = ?", (eid,)).fetchone()
            items.append(ReferenceView(**base, state="preserved", preserved=PreservedRef(
                evidence_id=eid, sha256=r["sha256"], retained_at=r["retained_at"], expires_at=r["expires_at"])))
            continue
        status, reason, link, event = _lookup(request, conn, who, job_id, ref)
        if status == "found" and event is not None:
            items.append(ReferenceView(**base, state="live", link=link, event=event))
        else:
            items.append(ReferenceView(**base, state="unresolved", reason=reason or status, link=link))
    audit(conn, who.user_id, "case.references", "case", case_id, "granted")
    return ReferencePage(case_id=case_id, total=len(cited), offset=offset, items=tuple(items))


# Retained evidence -------------------------------------------------------------------------------------------

def _retained(row: sqlite3.Row, names: dict[str, str]) -> RetainedView:
    try:
        body = json.loads(row["ref_json"])
    except ValueError:
        body = None
    return RetainedView(evidence_id=row["id"], case_id=row["case_id"], kind=pv.body_kind(row), sha256=row["sha256"],
                        retained_by=row["retained_by"], retained_by_name=names.get(row["retained_by"], ""),
                        authorized_by=row["authorized_by"],
                        authorized_by_name=names.get(row["authorized_by"]) if row["authorized_by"] else None,
                        request_id=row["request_id"], reason=row["reason"], retained_at=row["retained_at"],
                        expires_at=row["expires_at"], body=body if isinstance(body, dict) else None,
                        integrity=pv.verify(row))


def _names(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT id, username FROM users").fetchall())


@router.get("/cases/{case_id}/preserved")
def case_preserved(case_id: str, conn: Conn, who: Evidence) -> list[RetainedView]:
    load_in_scope(conn, who, "case", case_id, action="evidence.list")
    names = _names(conn)
    rows = conn.execute("SELECT * FROM retained_evidence WHERE case_id = ? AND (expires_at IS NULL OR expires_at > ?) "
                        "ORDER BY retained_at, id", (case_id, ts(now_utc()))).fetchall()
    audit(conn, who.user_id, "evidence.list", "case", case_id, "granted")
    return [_retained(r, names) for r in rows]


def _evidence(conn: sqlite3.Connection, who: Principal, evidence_id: str, action: str) -> sqlite3.Row:
    row = load_in_scope(conn, who, "evidence", evidence_id, action=action)
    if row["expires_at"] and row["expires_at"] <= ts(now_utc()):
        raise ApiError(410, "evidence_expired", "the retained evidence has expired")
    return row


@router.get("/evidence/{evidence_id}")
def evidence(evidence_id: str, conn: Conn, who: Evidence) -> RetainedView:
    row = _evidence(conn, who, evidence_id, "read")
    audit(conn, who.user_id, "evidence.read", "evidence", evidence_id, "granted")
    return _retained(row, _names(conn))


@router.post("/evidence/{evidence_id}/verify")
def verify_evidence(evidence_id: str, conn: Conn, who: Evidence) -> pv.IntegrityCheck:
    """Recompute the SHA-256 of the stored body and compare it with the hash recorded at retention."""
    row = _evidence(conn, who, evidence_id, "evidence.verify")
    check = pv.verify(row)
    audit(conn, who.user_id, "evidence.verify", "evidence", evidence_id, "intact" if check.intact else "mismatch")
    return check


# Preservation requests ---------------------------------------------------------------------------------------

@router.post("/cases/{case_id}/preservation-requests", status_code=201)
def request_preservation(case_id: str, body: NewPreservation, conn: Conn, who: Requester) -> pv.RequestView:
    """Ask for one reference cited by a finding or alert of this case to be preserved. Nothing is read or stored
    until an approver authorizes the request."""
    load_in_scope(conn, who, "case", case_id, action="evidence.preserve.request")
    if not cm.is_open(conn, case_id):
        raise _refused(conn, who, "evidence.preserve.request", "case", case_id,
                       pv.PreservationRefused(409, "case_closed", "reopen the case to request preservation"))
    entry = _citations(conn, case_id).get((body.job_id, pv.ref_key(body.ref)))
    if entry is None:
        raise _refused(conn, who, "evidence.preserve.request", "case", case_id,
                       pv.PreservationRefused(422, "reference_not_cited", "only a reference cited by a finding or "
                                                                          "alert of this case can be preserved"))
    _, by = entry
    try:
        req = pv.request(conn, case_id=case_id, job_id=body.job_id, ref=body.ref, reason=body.reason,
                         requester=who.user_id, finding_id=by.findings[0] if by.findings else None,
                         alert_id=by.alerts[0] if by.alerts else None)
    except pv.PreservationRefused as e:
        raise _refused(conn, who, "evidence.preserve.request", "case", case_id, e) from None
    audit(conn, who.user_id, "evidence.preserve.request", "preservation", req.request_id, "pending")
    return req


@router.get("/cases/{case_id}/preservation-requests")
def case_preservation_requests(case_id: str, conn: Conn, who: Reader) -> list[pv.RequestView]:
    load_in_scope(conn, who, "case", case_id)
    return pv.list_requests(conn, case_id=case_id)


@router.get("/preservation-requests/pending")
def pending_preservation(conn: Conn, who: Authorizer) -> list[pv.RequestView]:
    """Requests awaiting a decision that this approver did not make: references and reasons, never content."""
    return pv.list_requests(conn, state="pending", exclude_requester=who.user_id)


def _decidable(conn: sqlite3.Connection, who: Principal, request_id: str, action: str) -> pv.RequestView:
    try:
        return pv.check_decider(conn, request_id, who.user_id)
    except pv.PreservationRefused as e:
        raise _refused(conn, who, action, "preservation", request_id, e) from None


@router.post("/preservation-requests/{request_id}/authorize")
def authorize_preservation(request_id: str, body: Decision, request: Request, conn: Conn,
                           who: Authorizer) -> pv.RequestView:
    """Authorize and carry out one preservation. The record is read again under the requester's current case
    access and the run's frozen scope; if the requester lost access, the case closed or the record cannot be read
    (expired, unavailable, outside scope) the request is recorded as failed and nothing is retained."""
    action = "evidence.preserve"
    req = _decidable(conn, who, request_id, action)
    try:  # claim before the source read: a concurrent refusal, withdrawal or authorization now finds it taken
        claim = pv.claim(conn, request_id, who.user_id)
    except pv.PreservationRefused as e:
        raise _refused(conn, who, action, "preservation", request_id, e) from None
    conn.commit()  # visible to the others, and the write lock is not held across the source read
    try:
        return _authorize_claimed(request, conn, who, req, body, claim)
    except pv.PreservationRefused as e:  # the claim was taken over after CLAIM_TIMEOUT: nothing of ours is kept
        conn.rollback()  # drop any excerpt written under the lost claim before the refusal is audited
        raise _refused(conn, who, action, "preservation", request_id, e) from None
    except Exception:
        conn.rollback()
        pv.decide(conn, request_id, who.user_id, "failed", note=body.note, failure_code="internal_error", claim=claim)
        audit(conn, who.user_id, action, "preservation", request_id, "internal_error")
        conn.commit()
        raise


def _authorize_claimed(request: Request, conn: sqlite3.Connection, who: Principal, req: pv.RequestView,
                       body: Decision, claim: str) -> pv.RequestView:
    action, request_id = "evidence.preserve", req.request_id

    def fail(code: str) -> pv.RequestView:
        out = pv.decide(conn, request_id, who.user_id, "failed", note=body.note, failure_code=code, claim=claim)
        audit(conn, who.user_id, action, "preservation", request_id, code)
        return out

    requester = principal_for_user(conn, req.requested_by)
    if requester is None or not is_member(conn, req.case_id, req.requested_by) or not \
            {"evidence.read", "evidence.preserve.request"} <= requester.permissions:
        return fail("requester_lost_access")
    if not cm.is_open(conn, req.case_id):
        return fail("case_closed")
    status, reason, _, event = _lookup(request, conn, requester, req.job_id, req.ref)
    if status != "found" or event is None:
        return fail(f"{status}:{reason}" if reason else status)
    job = conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (req.job_id,)).fetchone()
    plan = RunPlan.model_validate_json(job[0])
    try:
        eid = pv.preserve(conn, req, run_id=plan.run_id, event=event.model_dump(mode="json"), authorizer=who.user_id,
                          retention_days=plan.retention.retained_evidence_days)
    except pv.PreservationRefused as e:
        return fail(e.code)
    out = pv.decide(conn, request_id, who.user_id, "preserved", note=body.note, evidence_id=eid, claim=claim)
    audit(conn, who.user_id, action, "evidence", eid, "preserved")
    return out


@router.post("/preservation-requests/{request_id}/refuse")
def refuse_preservation(request_id: str, body: Refusal, conn: Conn, who: Authorizer) -> pv.RequestView:
    _decidable(conn, who, request_id, "evidence.preserve.refuse")
    try:
        out = pv.decide(conn, request_id, who.user_id, "refused", note=body.note)
    except pv.PreservationRefused as e:
        raise _refused(conn, who, "evidence.preserve.refuse", "preservation", request_id, e) from None
    audit(conn, who.user_id, "evidence.preserve.refuse", "preservation", request_id, "refused")
    return out


@router.post("/preservation-requests/{request_id}/withdraw")
def withdraw_preservation(request_id: str, conn: Conn, who: Requester) -> pv.RequestView:
    load_in_scope(conn, who, "preservation", request_id, action="evidence.preserve.withdraw")
    try:
        out = pv.withdraw(conn, request_id, who.user_id)
    except pv.PreservationRefused as e:
        raise _refused(conn, who, "evidence.preserve.withdraw", "preservation", request_id, e) from None
    audit(conn, who.user_id, "evidence.preserve.withdraw", "preservation", request_id, "withdrawn")
    return out
