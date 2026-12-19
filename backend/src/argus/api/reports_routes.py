"""Local reports (17B, 17C): every format from one approved report model per case, run or finding.

    GET  /report-formats                                                    formats and their availability (17C)
    GET  /cases/{case_id}/report?job_id&finding_id&profile&exclude&format&briefing   draft: redacted model, content
                                                                            hash and (with a previewable format) its
                                                                            rendering
    GET  /cases/{case_id}/report/render?...&format&briefing                 draft rendering as a download
    PUT  /cases/{case_id}/report/recommendations   {job_id, finding_id, text}   analyst-entered recommendations
    POST /cases/{case_id}/reports    {job_id, finding_id, statement, content_sha256}   reviewer sign-off: an
                                                                            immutable report version
    GET  /cases/{case_id}/reports                                           signed versions (metadata)
    GET  /reports/{version_id}?profile&exclude                              a version, its integrity and model
    POST /reports/{version_id}/exports   {format, briefing, profile | exclude}   an export record (hash of the bytes)
    GET  /exports/{export_id}                                               download: membership re-checked, the
                                                                            bytes rendered again and hash-checked

Reconciliation (09C): every run block carries the run's reconciliation summary (omitted periods by source and
complete gaps, unresolved identities by reason, aggregate-versus-detailed differences; argus.evaluation.reconcile).
When any run needs it, sign-off requires `reconciliation_acknowledged: true` (else 409 reconciliation_unacknowledged)
and the signed version records the acknowledgement.

Access: every path goes through `load_in_scope` (404 for non-members, audited); drafts and versions need
cases.read, recommendations and sign-off cases.write, exports exports.read. The model is gathered only from the
report's case: other cases never appear (a selection copied from another case names it only to its members; source
status omits other investigations). Redaction is applied to the model before any renderer runs. Evidence states are
computed without contacting sources: preserved (authorized excerpt), unresolved (run data or scope expired, source
removed) or live (re-readable through the run's evidence lookup until `live_until`; not re-read for the report).

Formats (17C, argus.reports.formats): a format whose renderer is unavailable is refused (422 renderer_unavailable;
410 for a recorded export) and left out of sign-off hashes. `briefing` renders the short briefing of the same model
and redaction; a version records a hash per enabled rendering (`md`, `briefing:md`, ...), an export its key.
"""

import json
import sqlite3
import uuid
from collections.abc import Iterable
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field, TypeAdapter

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases import is_member
from argus.cases import manage as cm
from argus.cases import preservation as pv
from argus.cases import selection as sel
from argus.contracts import Contract, ErrorEnvelope, EventRef, Interval, RunPlan, UtcDatetime
from argus.db import audit, get_source, now_utc, retention_expiry, ts
from argus.db.idempotency import serialize
from argus.discovery import challenge as ch
from argus.discovery import findings as finding_store
from argus.evaluation import reconcile
from argus.reports import formats as rf
from argus.reports import model as rm
from argus.reports.formats import Format
from argus.reports.render import CSP

from . import discovery_routes, runs
from .deps import require_module
from .errors import ApiError

# 21B: every route answers 424 module_unavailable while the reports module is not available; stored rows are kept.
router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}},
                   dependencies=[Depends(require_module("reports"))])

Reader = Annotated[Principal, Depends(require("cases.read"))]
Writer = Annotated[Principal, Depends(require("cases.write"))]
Exporter = Annotated[Principal, Depends(require("exports.read"))]

_REFS = TypeAdapter(tuple[EventRef, ...])
ExcludeQuery = Annotated[list[rm.Exclusion], Query()]


# Gathering ---------------------------------------------------------------------------------------------------

def _names(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT id, username FROM users").fetchall())


def _scope(conn: sqlite3.Connection, who: Principal, case_id: str, job_id: str | None, finding_id: str | None
           ) -> rm.ReportScope:
    """Validate the report scope inside the case. Objects of other cases answer 404 like missing ones."""
    if finding_id:
        f = finding_store.load(conn, finding_id)
        if f is None or f.case_id != case_id or (job_id and f.job_id != job_id):
            raise ApiError(404, "not_found", "not found")
        return rm.ReportScope(kind="finding", case_id=case_id, job_id=f.job_id, finding_id=finding_id)
    if job_id:
        row = conn.execute("SELECT case_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or row[0] != case_id:
            raise ApiError(404, "not_found", "not found")
        return rm.ReportScope(kind="job", case_id=case_id, job_id=job_id)
    return rm.ReportScope(kind="case", case_id=case_id)


def _selection(conn: sqlite3.Connection, who: Principal, job_id: str) -> rm.SelectionBlock:
    row = conn.execute("SELECT * FROM selections WHERE job_id = ? ORDER BY created_at LIMIT 1", (job_id,)).fetchone()
    if row is None:
        return rm.SelectionBlock(recorded=False, method="direct_launch")
    s = sel.to_selection(row)
    source_case = s.source_case_id if s.source_case_id and is_member(conn, s.source_case_id, who.user_id) else None
    return rm.SelectionBlock(
        recorded=True, selection_id=s.selection_id, method=s.method.value, origin=s.origin, raw_count=s.raw_count,
        unique_count=s.unique_count, duplicates_removed=s.duplicates_removed,
        exclusions=tuple(rm.ExclusionCount(reason=e.reason.value, count=e.count) for e in s.exclusions),
        seed=s.seed, as_of=s.as_of, sample_size=s.sample_size, eligible_count=s.eligible_count, shortage=s.shortage,
        roster=f"{s.roster.id}@{s.roster.version}" if s.roster else None, source_case=source_case)


def _policy(request: Request, conn: sqlite3.Connection, who: Principal, job_id: str) -> rm.PolicyBlock:
    try:
        r = discovery_routes.coverage_policy(job_id, request, conn, who)
    except ApiError as e:
        return rm.PolicyBlock(state="unavailable", reason=e.envelope.code)
    return rm.PolicyBlock(state="available", requested=r.policy.requested.value, label=r.label, reasons=r.reasons,
                          sampled_stages=tuple(s.value for s in r.sampled_stages), policy_recorded=r.policy_recorded)


def _run(request: Request, conn: sqlite3.Connection, who: Principal, row: sqlite3.Row) -> rm.RunBlock:
    plan = RunPlan.model_validate_json(row["plan_json"])
    cov = runs.coverage(row["id"], request, conn, who)
    status = {s.id: s for s in cov.sources}
    by_source: dict[str, list[rm.WindowBlock]] = {s: [] for s in plan.source_ids}
    for w in cov.windows:
        by_source.setdefault(w.source_id, []).append(rm.WindowBlock(
            start=w.start, end=w.end, state=w.state, events=w.events if w.state == "examined" else None,
            events_observed=w.events_observed if w.state == "incomplete" else None))
    coverage = []
    for src, windows in by_source.items():
        st = status.get(src)  # other investigations listed by the status view are never copied
        coverage.append(rm.SourceCoverage(source_id=src, status=st.state if st else "unknown",
                                          last_success_at=st.last_success_at if st else None,
                                          last_failure_code=st.last_failure_code if st else None,
                                          windows=tuple(windows)))
    return rm.RunBlock(job_id=row["id"], run_id=plan.run_id, state=row["state"], test=plan.test,
                       purpose=plan.purpose, actor=plan.actor, scope_ref=plan.scope_ref, interval=plan.interval,
                       source_ids=plan.source_ids, subject_ids=plan.subject_ids, modules=plan.modules,
                       analysis_mode=plan.analysis_mode.value, plan_hash=row["plan_hash"],
                       selection=_selection(conn, who, row["id"]), coverage_state=cov.state,
                       coverage=tuple(coverage), policy=_policy(request, conn, who, row["id"]),
                       reconciliation=reconcile.report_block(conn, row["id"],
                                                             getattr(request.app.state, "identity_directory", None)))


def _ref(r: EventRef) -> rm.RefBlock:
    return rm.RefBlock(source_id=r.source_id, source_event_id=r.source_event_id, raw_locator=r.raw_locator)


class _Evidence:
    """Evidence state per (job, reference) without contacting a source."""

    def __init__(self, conn: sqlite3.Connection, case_id: str):
        self.conn, self.now = conn, ts(now_utc())
        self.excerpts = pv.live_excerpts(conn, case_id)
        self.jobs: dict[str, tuple[str | None, str | None]] = {}

    def _job(self, job_id: str) -> tuple[str | None, str | None]:
        """(unresolved reason or None, live until)."""
        if job_id not in self.jobs:
            conn = self.conn
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            plan = RunPlan.model_validate_json(row["plan_json"])
            scope = conn.execute("SELECT valid_until FROM scopes WHERE id = ?", (plan.scope_ref,)).fetchone()
            data = conn.execute("SELECT max(expires_at) FROM checkpoints WHERE job_id = ?", (job_id,)).fetchone()[0]
            limits = [x for x in (data, scope[0] if scope else None) if x]
            until = min(limits) if limits else None
            reason = ("run_data_expired" if runs._run_data_expired(conn, row)
                      else "scope_expired" if scope and scope[0] and scope[0] <= self.now
                      else "expired" if until and until <= self.now else None)
            self.jobs[job_id] = (reason, until)
        return self.jobs[job_id]

    def item(self, job_id: str, ref: EventRef) -> rm.EvidenceItem:
        if eid := self.excerpts.get((job_id, pv.ref_key(ref))):
            row = self.conn.execute("SELECT * FROM retained_evidence WHERE id = ?", (eid,)).fetchone()
            body = pv.PreservedExcerpt.model_validate_json(row["ref_json"])
            return rm.EvidenceItem(ref=_ref(ref), state="preserved", evidence_id=eid, sha256=row["sha256"],
                                   intact=pv.verify(row).intact, excerpt=body.fields.model_dump(mode="json"))
        reason, until = self._job(job_id)
        if reason is None and get_source(self.conn, ref.source_id) is None:
            reason = "source_removed"
        if reason:
            return rm.EvidenceItem(ref=_ref(ref), state="unresolved", reason=reason, live_until=until)
        return rm.EvidenceItem(ref=_ref(ref), state="live", live_until=until)


def _claim(c) -> rm.ClaimBlock:
    return rm.ClaimBlock(text=c.text, kind=c.kind, verification=c.verification,
                         verification_reason=c.verification_reason, refs=tuple(_ref(r) for r in c.event_refs),
                         count=c.count)


def _unique(refs: Iterable[EventRef]) -> list[EventRef]:
    seen, out = set(), []
    for r in refs:
        if (k := pv.ref_key(r)) not in seen:
            seen.add(k)
            out.append(r)
    return out


def _finding(conn: sqlite3.Connection, f: finding_store.StoredFinding, ev: _Evidence, names: dict[str, str]
             ) -> rm.FindingBlock:
    x = f.finding
    p = x.model_provenance
    challenges = []
    for r in ch.records(conn, x.finding_id):
        challenges.append(rm.ChallengeBlock(
            kind=r.kind, at=r.at, analyst=r.analyst, base_version=r.base_version, result_version=r.result_version,
            reason=r.reason, model_state=r.model.state if r.model else None,
            outcomes=tuple(rm.OutcomeBlock(claim=o.claim, final=o.final, reason=o.reason, action=o.action)
                           for o in r.outcomes),
            decision=f"{r.decision.decision} claim {r.decision.claim}" if r.decision else None))
    return rm.FindingBlock(
        finding_id=x.finding_id, version=x.version, job_id=f.job_id, run_id=x.run_id, subject_ref=x.subject_ref,
        period=x.period, disposition=x.disposition.state, disposition_by=x.disposition.analyst,
        disposition_reason=x.disposition.reason, severity=x.severity, evidence_confidence=x.evidence_confidence,
        novelty=x.novelty, uncertainty=x.uncertainty, review_state=f.review_state,
        model=f"{p.provider}/{p.model}" + (f" prompt {p.prompt_version}" if p.prompt_version else "") if p else None,
        created_by=names.get(f.created_by, f.created_by), created_at=f.created_at,
        claims=tuple(_claim(c) for c in x.claims), contrary=tuple(_claim(c) for c in x.contrary_evidence),
        missing_evidence=x.missing_evidence,
        removed_claims=tuple(rm.RemovedClaimBlock(text=r.claim.text, by=r.by, reason=r.reason, at=r.at)
                             for r in f.removed_claims),
        evidence=tuple(ev.item(f.job_id, r) for r in _unique((*x.event_refs, *(r for c in x.claims
                                                                               for r in c.event_refs)))),
        mappings=tuple(rm.MappingBlock(
            framework=m.framework, technique_id=m.technique_id, catalog_version=m.catalog_version,
            catalog_sha256=m.catalog_sha256, analyst_decision=m.analyst_decision, source=m.source,
            matched_facts=m.matched_facts, contrary_facts=m.contrary_facts, decided_by=m.decided_by,
            decided_at=m.decided_at, note=m.note) for m in x.framework_mappings),
        challenges=tuple(challenges))


def _recommendations(conn: sqlite3.Connection, scope: rm.ReportScope) -> str | None:
    row = conn.execute("SELECT text FROM report_recommendations WHERE case_id = ? AND scope_key = ?",
                       (scope.case_id, scope.key)).fetchone()
    return row[0] if row else None


def build(request: Request, conn: sqlite3.Connection, who: Principal, scope: rm.ReportScope) -> rm.ReportModel:
    """The full (unredacted) report model of the scope, from server state now. The caller checked membership."""
    case_id = scope.case_id
    names = _names(conn)
    case = cm.summary(conn, conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone(), names)
    if scope.kind == "finding":
        stored = [finding_store.load(conn, scope.finding_id)]
    else:
        stored = finding_store.for_case(conn, case_id, scope.job_id)
    if scope.kind == "case":
        job_rows = conn.execute("SELECT * FROM jobs WHERE case_id = ? ORDER BY created_at, id", (case_id,)).fetchall()
    else:
        job_rows = conn.execute("SELECT * FROM jobs WHERE id = ? AND case_id = ?", (scope.job_id, case_id)).fetchall()
    run_blocks = tuple(_run(request, conn, who, r) for r in job_rows)
    ev = _Evidence(conn, case_id)
    findings = tuple(_finding(conn, f, ev, names) for f in stored)
    # Read-only: alerts are written only through argus.alerts (publication boundary), never from here.
    alert_items = [rm.AlertItem(
        alert_id=a["id"], job_id=a["job_id"], status=a["status"], mode=a["mode"],
        origin="rule" if a["rule_ref"] else "manual", rule_ref=a["rule_ref"], finding_id=a["finding_id"],
        subject_ref=a["subject_ref"], period=Interval(start=a["period_start"], end=a["period_end"]),
        reason=a["reason"], author=names.get(a["author"], a["author"]),
        evidence=len(_REFS.validate_json(a["evidence_json"])))
        for a in conn.execute(
            "SELECT * FROM alerts WHERE case_id = ? AND (? IS NULL OR job_id = ?) AND (? IS NULL OR finding_id = ?) "
            "AND (expires_at IS NULL OR expires_at > ?) ORDER BY period_start, created_at, id",
            (case_id, scope.job_id if scope.kind == "job" else None, scope.job_id,
             scope.finding_id, scope.finding_id, ts(now_utc())))]
    notes = tuple(rm.NoteBlock(note_id=n.note_id, author=n.author_name, created_at=n.created_at, text=n.text,
                               corrects=n.corrects) for n in cm.notes(conn, case_id))
    if scope.kind == "finding":
        f = findings[0]
        period = rm.PeriodBlock(start=f.period.start, end=f.period.end, basis="finding")
    elif run_blocks:
        period = rm.PeriodBlock(start=min(r.interval.start for r in run_blocks),
                                end=max(r.interval.end for r in run_blocks),
                                basis="run" if scope.kind == "job" else "runs")
    else:
        period = None
    model = rm.ReportModel(
        scope=scope, generated_at=now_utc(), generated_by=who.username,
        case=rm.CaseBlock(case_id=case.case_id, title=case.title, owner=case.owner_name, outcome=case.outcome,
                          outcome_note=case.outcome_note, outcome_at=case.outcome_at, created_at=case.created_at),
        period=period, runs=run_blocks, findings=findings, alerts=tuple(alert_items), notes=notes,
        recommendations=_recommendations(conn, scope), totals=rm.compute_totals(rm.ReportModel.model_construct(
            runs=run_blocks, findings=findings, alerts=tuple(alert_items), notes=notes)))
    return model


def _render(m: rm.ReportModel, fmt: str, draft: bool = False, briefing: bool = False, status: int = 422) -> bytes:
    try:
        return rf.render(m, fmt, draft=draft, briefing=briefing)
    except rf.RendererUnavailable as e:
        raise ApiError(status, "renderer_unavailable", "this report format is not available on this server",
                       {"format": fmt, "reason": e.reason}) from None


def _redaction(profile: str | None, exclude: Iterable[str] | None) -> rm.Redaction:
    try:
        return rm.Redaction.of(profile, tuple(exclude or ()))
    except KeyError:
        raise ApiError(422, "profile_unknown", "unknown redaction profile",
                       {"profiles": list(rm.PROFILES)}) from None


# Formats -----------------------------------------------------------------------------------------------------

@router.get("/report-formats")
def report_formats(who: Reader) -> list[rf.FormatInfo]:
    """Every report format with its availability; the UI offers only the available ones."""
    return rf.describe()


# Drafts ------------------------------------------------------------------------------------------------------

class ReportDraft(Contract):
    content_sha256: str  # of the full model content; the reviewer signs exactly this
    profiles: dict[str, tuple[str, ...]]
    model: rm.ReportModel  # redacted per the requested profile
    format: Format | None = None
    briefing: bool = False
    rendered: str | None = None  # the draft rendering of a previewable (text) format: inert text; HTML only ever
    # shown in a sandboxed frame. Binary formats (PDF, DOCX, XLSX) are downloaded through /report/render.


def _draft(request: Request, conn: sqlite3.Connection, who: Principal, case_id: str, job_id: str | None,
           finding_id: str | None, action: str) -> tuple[rm.ReportModel, rm.ReportScope]:
    load_in_scope(conn, who, "case", case_id, action=action)
    scope = _scope(conn, who, case_id, job_id, finding_id)
    return build(request, conn, who, scope), scope


@router.get("/cases/{case_id}/report")
def report_draft(case_id: str, request: Request, conn: Conn, who: Reader, job_id: str | None = None,
                 finding_id: str | None = None, profile: str | None = None, exclude: ExcludeQuery = None,
                 format: Format | None = None, briefing: bool = False) -> ReportDraft:
    if exclude is None:
        exclude = []
    full, _ = _draft(request, conn, who, case_id, job_id, finding_id, "report.draft")
    red = rm.redact(full, _redaction(profile, exclude), _names(conn))
    content = _render(red, format, draft=True, briefing=briefing) if format else None
    audit(conn, who.user_id, "report.draft", "case", case_id, red.redaction.profile)
    return ReportDraft(content_sha256=rm.content_sha256(full), profiles=rm.PROFILES, model=red, format=format,
                       briefing=briefing, rendered=content.decode("utf-8")
                       if content is not None and rf.RENDERERS[format].previewable else None)


def _download(content: bytes, fmt: str, filename: str, sha: str) -> Response:
    headers = {"Content-Disposition": f'attachment; filename="{filename}"', "X-Content-Type-Options": "nosniff",
               "Cache-Control": "no-store", "X-Report-SHA256": sha}
    if fmt == "html":
        headers["Content-Security-Policy"] = CSP
    return Response(content=content, media_type=rf.RENDERERS[fmt].content_type, headers=headers)


@router.get("/cases/{case_id}/report/render")
def report_draft_render(case_id: str, format: Format, request: Request, conn: Conn, who: Reader,
                        job_id: str | None = None, finding_id: str | None = None, profile: str | None = None,
                        exclude: ExcludeQuery = None, briefing: bool = False) -> Response:
    if exclude is None:
        exclude = []
    full, _ = _draft(request, conn, who, case_id, job_id, finding_id, "report.draft_render")
    red = rm.redact(full, _redaction(profile, exclude), _names(conn))
    content = _render(red, format, draft=True, briefing=briefing)
    audit(conn, who.user_id, "report.draft_render", "case", case_id,
          f"{rf.key(format, briefing)} {red.redaction.profile}")
    kind = "briefing" if briefing else "report"
    return _download(content, format, f"{kind}-draft-{case_id}.{format}", rm.sha256(content))


class Recommendations(Contract):
    job_id: str | None = None
    finding_id: str | None = None
    text: str = Field(max_length=8000)  # empty: cleared


class RecommendationsView(Contract):
    scope: rm.ReportScope
    text: str | None


@router.put("/cases/{case_id}/report/recommendations")
def set_recommendations(case_id: str, body: Recommendations, conn: Conn, who: Writer) -> RecommendationsView:
    load_in_scope(conn, who, "case", case_id, action="report.recommendations")
    scope = _scope(conn, who, case_id, body.job_id, body.finding_id)
    text = body.text.strip()
    if text:
        conn.execute("INSERT INTO report_recommendations (case_id, scope_key, text, updated_by, updated_at) "
                     "VALUES (?, ?, ?, ?, ?) ON CONFLICT (case_id, scope_key) DO UPDATE SET text = excluded.text, "
                     "updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                     (case_id, scope.key, text, who.user_id, ts(now_utc())))
    else:
        conn.execute("DELETE FROM report_recommendations WHERE case_id = ? AND scope_key = ?", (case_id, scope.key))
    audit(conn, who.user_id, "report.recommendations", "case", case_id, "set" if text else "cleared")
    return RecommendationsView(scope=scope, text=text or None)


# Signed versions ---------------------------------------------------------------------------------------------

class SignOffRequest(Contract):
    job_id: str | None = None
    finding_id: str | None = None
    statement: str = Field(min_length=1, max_length=2000)
    content_sha256: str = Field(min_length=64, max_length=64)  # the draft the reviewer read
    # 09C: required when a run of the report has omitted periods or unresolved (or unknown) identities
    reconciliation_acknowledged: bool = False


class Integrity(Contract):
    model_sha256_ok: bool
    totals_ok: bool
    intact: bool


class VersionSummary(Contract):
    version_id: str
    case_id: str
    scope: rm.ReportScope
    version: int
    signed_by: str
    signed_at: UtcDatetime
    statement: str
    model_sha256: str
    content_sha256: str
    rendered_sha256: dict[str, str]
    expires_at: UtcDatetime | None = None


class VersionView(VersionSummary):
    integrity: Integrity
    model: rm.ReportModel | None  # redacted per the requested profile; None when the stored model is not intact


def _summary(row: sqlite3.Row, names: dict[str, str]) -> VersionSummary:
    return VersionSummary(
        version_id=row["id"], case_id=row["case_id"],
        scope=rm.ReportScope(kind=row["scope_kind"], case_id=row["case_id"], job_id=row["job_id"],
                             finding_id=row["finding_id"]),
        version=row["version"], signed_by=names.get(row["signed_by"], row["signed_by"]), signed_at=row["signed_at"],
        statement=row["statement"], model_sha256=row["model_sha256"], content_sha256=row["content_sha256"],
        rendered_sha256=json.loads(row["rendered_json"]), expires_at=row["expires_at"])


def _load_version(row: sqlite3.Row) -> tuple[rm.ReportModel | None, Integrity]:
    hash_ok = rm.sha256(row["model_json"]) == row["model_sha256"]
    try:
        m = rm.ReportModel.model_validate_json(row["model_json"])
        rm.verified_totals(m)
        totals_ok = True
    except ValueError:
        return None, Integrity(model_sha256_ok=hash_ok, totals_ok=False, intact=False)
    return m, Integrity(model_sha256_ok=hash_ok, totals_ok=totals_ok, intact=hash_ok and totals_ok)


@router.post("/cases/{case_id}/reports", status_code=201)
def sign_off(case_id: str, body: SignOffRequest, request: Request, conn: Conn, who: Writer) -> VersionView:
    """The reviewer signs the report exactly as previewed: the model is rebuilt now and must still have the
    previewed content hash (else 409 report_changed). The signed model and the hashes of its renderings are stored
    as an immutable version."""
    full, scope = _draft(request, conn, who, case_id, body.job_id, body.finding_id, "report.sign_off")
    current = rm.content_sha256(full)
    if current != body.content_sha256:
        audit(conn, who.user_id, "report.sign_off", "case", case_id, "report_changed")
        raise ApiError(409, "report_changed", "the report changed since it was previewed; review it again",
                       {"content_sha256": current})
    pending = [r.job_id for r in full.runs if r.reconciliation is None or r.reconciliation.needs_acknowledgement]
    if pending and not body.reconciliation_acknowledged:
        audit(conn, who.user_id, "report.sign_off", "case", case_id, "reconciliation_unacknowledged")
        raise ApiError(409, "reconciliation_unacknowledged", "acknowledge the omitted periods and unresolved "
                       "identities shown in the report's reconciliation before signing", {"job_ids": pending})
    serialize(conn)  # number and insert under the write lock: a concurrent sign-off gets the next number
    version = conn.execute("SELECT coalesce(max(version), 0) + 1 FROM report_versions WHERE case_id = ? AND "
                           "scope_kind = ? AND job_id IS ? AND finding_id IS ?",
                           (case_id, scope.kind, scope.job_id, scope.finding_id)).fetchone()[0]
    now = now_utc()
    signed = full.model_copy(update={"sign_off": rm.SignOff(reviewer_id=who.user_id, reviewer=who.username,
                                                            signed_at=now, statement=body.statement.strip(),
                                                            version=version,
                                                            reconciliation_acknowledged=bool(pending))})
    text = rm.model_json(signed)
    signed = rm.ReportModel.model_validate_json(text)  # exactly what is stored
    rendered = rf.signed_hashes(signed)  # every enabled format, report and briefing
    vid = f"rpt-{uuid.uuid4().hex[:20]}"
    conn.execute("INSERT INTO report_versions (id, case_id, scope_kind, job_id, finding_id, version, model_json, "
                 "model_sha256, content_sha256, rendered_json, signed_by, signed_at, statement, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (vid, case_id, scope.kind, scope.job_id, scope.finding_id, version, text, rm.sha256(text), current,
                  json.dumps(rendered, sort_keys=True), who.user_id, ts(now), body.statement.strip(),
                  retention_expiry(conn, "report_versions", now)))
    audit(conn, who.user_id, "report.sign_off", "report", vid, f"version {version}")
    row = conn.execute("SELECT * FROM report_versions WHERE id = ?", (vid,)).fetchone()
    model, integrity = _load_version(row)
    return VersionView(**dict(_summary(row, _names(conn))), integrity=integrity, model=model)


@router.get("/cases/{case_id}/reports")
def list_versions(case_id: str, conn: Conn, who: Reader) -> list[VersionSummary]:
    load_in_scope(conn, who, "case", case_id, action="report.list")
    names = _names(conn)
    return [_summary(r, names) for r in conn.execute(
        "SELECT * FROM report_versions WHERE case_id = ? AND (expires_at IS NULL OR expires_at > ?) "
        "ORDER BY signed_at, id", (case_id, ts(now_utc())))]


def _version_row(conn: sqlite3.Connection, who: Principal, version_id: str, action: str) -> sqlite3.Row:
    row = load_in_scope(conn, who, "report", version_id, action=action)
    if row["expires_at"] and row["expires_at"] <= ts(now_utc()):
        raise ApiError(404, "not_found", "not found")
    return row


@router.get("/reports/{version_id}")
def get_version(version_id: str, conn: Conn, who: Reader, profile: str | None = None,
                exclude: ExcludeQuery = None) -> VersionView:
    if exclude is None:
        exclude = []
    row = _version_row(conn, who, version_id, "report.read")
    names = _names(conn)
    model, integrity = _load_version(row)
    red = rm.redact(model, _redaction(profile, exclude), names) if model else None
    audit(conn, who.user_id, "report.read", "report", version_id, "granted")
    return VersionView(**dict(_summary(row, names)), integrity=integrity, model=red)


# Exports -----------------------------------------------------------------------------------------------------

class ExportRequest(Contract):
    format: Format
    briefing: bool = False
    profile: str | None = None
    exclude: tuple[rm.Exclusion, ...] = ()


class ExportView(Contract):
    export_id: str
    version_id: str
    case_id: str
    format: Format
    briefing: bool = False
    redaction: rm.Redaction
    sha256: str
    created_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    download: str


def _intact(conn: sqlite3.Connection, who: Principal, row: sqlite3.Row, action: str) -> rm.ReportModel:
    model, integrity = _load_version(row)
    if model is None or not integrity.intact:
        audit(conn, who.user_id, action, "report", row["id"], "integrity_failed")
        conn.commit()
        raise ApiError(409, "integrity_failed", "the stored report version failed its integrity check")
    return model


@router.post("/reports/{version_id}/exports", status_code=201)
def create_export(version_id: str, body: ExportRequest, conn: Conn, who: Exporter) -> ExportView:
    row = _version_row(conn, who, version_id, "export.create")
    model = _intact(conn, who, row, "export.create")
    red = rm.redact(model, _redaction(body.profile, body.exclude), _names(conn))
    sha = rm.sha256(_render(red, body.format, briefing=body.briefing))
    eid = f"exp-{uuid.uuid4().hex[:20]}"
    now = now_utc()
    limits = [x for x in (retention_expiry(conn, "exports", now), row["expires_at"]) if x]
    expires = min(limits) if limits else None
    conn.execute("INSERT INTO exports (id, case_id, created_by, format, created_at, expires_at, report_version_id, "
                 "profile_json, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (eid, row["case_id"], who.user_id, rf.key(body.format, body.briefing), ts(now), expires, version_id,
                  red.redaction.model_dump_json(), sha))
    audit(conn, who.user_id, "export.create", "export", eid,
          f"{rf.key(body.format, body.briefing)} {red.redaction.profile}")
    return ExportView(export_id=eid, version_id=version_id, case_id=row["case_id"], format=body.format,
                      briefing=body.briefing, redaction=red.redaction, sha256=sha, created_at=now, expires_at=expires,
                      download=f"/api/v1/exports/{eid}")


@router.get("/cases/{case_id}/exports")
def list_exports(case_id: str, conn: Conn, who: Exporter) -> list[ExportView]:
    load_in_scope(conn, who, "case", case_id, action="export.list")
    return [ExportView(export_id=r["id"], version_id=r["report_version_id"], case_id=r["case_id"],
                       format=rf.parse_key(r["format"])[0], briefing=rf.parse_key(r["format"])[1],
                       redaction=rm.Redaction.model_validate_json(r["profile_json"]),
                       sha256=r["sha256"], created_at=r["created_at"], expires_at=r["expires_at"],
                       download=f"/api/v1/exports/{r['id']}")
            for r in conn.execute("SELECT * FROM exports WHERE case_id = ? AND report_version_id IS NOT NULL AND "
                                  "(expires_at IS NULL OR expires_at > ?) ORDER BY created_at, id",
                                  (case_id, ts(now_utc())))]


@router.get("/exports/{export_id}", response_class=Response,
            responses={200: {"content": {r.content_type.split(";")[0]: {} for r in rf.RENDERERS.values()}}})
def download_export(export_id: str, conn: Conn, who: Exporter) -> Response:
    """Membership is checked on every download, so removing a member blocks it at once. The bytes are rendered
    again from the signed version under the recorded profile and must match the recorded hash."""
    row = load_in_scope(conn, who, "export", export_id, action="export.download")
    if row["expires_at"] and row["expires_at"] <= ts(now_utc()):
        raise ApiError(404, "not_found", "not found")
    if row["report_version_id"] is None:
        raise ApiError(410, "export_unavailable", "this export has no stored report version to render")
    version = conn.execute("SELECT * FROM report_versions WHERE id = ?", (row["report_version_id"],)).fetchone()
    model = _intact(conn, who, version, "export.download")
    fmt, briefing = rf.parse_key(row["format"])
    red = rm.redact(model, rm.Redaction.model_validate_json(row["profile_json"]), _names(conn))
    content = _render(red, fmt, briefing=briefing, status=410)  # its renderer was disabled since the export
    sha = rm.sha256(content)
    if sha != row["sha256"]:
        audit(conn, who.user_id, "export.download", "export", export_id, "integrity_failed")
        conn.commit()
        raise ApiError(409, "integrity_failed", "the rendered export does not match its recorded hash")
    audit(conn, who.user_id, "export.download", "export", export_id, "granted")
    kind = "briefing" if briefing else "report"
    return _download(content, fmt, f"{kind}-{version['case_id']}-v{version['version']}-{export_id}.{fmt}", sha)
