"""The approved report model (17B): one structure every renderer reads.

Built from server state (argus.api.reports_routes gathers it under the caller's case access); renderers never query
anything. Rules:
- Totals are derived. `compute_totals` recomputes every count from the components; `verified_totals` refuses a model
  whose stored totals disagree (a tampered or stale model is never rendered with invented counts). Unknown stays
  unknown: a source total is None when any examined window has no measured count.
- Redaction happens here, on the model, before any renderer sees it (`redact`). Excluded values are removed from
  their structured fields and replaced wherever they occur in text, so no format can reveal them.
- Record content is inert text everywhere: renderers escape it; nothing is executed, linked or fetched.
"""

import hashlib
import json
from collections import Counter
from datetime import date
from typing import Any, Literal

from pydantic import Field

from argus.contracts import ClaimCount, Contract, Interval, UtcDatetime

REPORT_KIND = "report/1"

Exclusion = Literal["subjects", "locators", "excerpts", "notes", "user_names", "recommendations"]
EXCLUSIONS: tuple[str, ...] = ("subjects", "locators", "excerpts", "notes", "user_names", "recommendations")

# Named redaction profiles. "full" excludes nothing; the others are fixed sets (custom sets are accepted too).
PROFILES: dict[str, tuple[str, ...]] = {
    "full": (),
    "pseudonymized": ("subjects",),
    "external": ("subjects", "locators", "excerpts", "notes", "user_names"),
}


class Redaction(Contract):
    profile: str = "full"  # a PROFILES name or "custom"
    exclude: tuple[Exclusion, ...] = ()

    @classmethod
    def named(cls, name: str) -> "Redaction":
        return cls(profile=name, exclude=PROFILES[name])

    @classmethod
    def of(cls, profile: str | None, exclude: tuple[str, ...] | None) -> "Redaction":
        """A named profile, or a custom exclusion set (`exclude` given). Raises KeyError / ValueError."""
        if exclude:
            return cls(profile="custom", exclude=tuple(x for x in EXCLUSIONS if x in set(exclude)))
        return cls.named(profile or "full")


class ReportScope(Contract):
    kind: Literal["case", "job", "finding"]
    case_id: str
    job_id: str | None = None
    finding_id: str | None = None

    @property
    def key(self) -> str:
        return {"case": "case", "job": f"job:{self.job_id}", "finding": f"finding:{self.finding_id}"}[self.kind]


class CaseBlock(Contract):
    case_id: str
    title: str
    owner: str
    outcome: str
    outcome_note: str | None = None
    outcome_at: UtcDatetime | None = None
    created_at: UtcDatetime


class PeriodBlock(Contract):
    start: UtcDatetime
    end: UtcDatetime
    basis: Literal["runs", "run", "finding"]


class ExclusionCount(Contract):
    reason: str
    count: int


class SelectionBlock(Contract):
    """05B selection record of a run, or how the run named its subjects without one."""

    recorded: bool  # False: launched directly for the subjects of its plan (no selection record)
    selection_id: str | None = None
    method: str
    origin: str | None = None
    raw_count: int | None = None
    unique_count: int | None = None
    duplicates_removed: int | None = None
    exclusions: tuple[ExclusionCount, ...] = ()
    seed: int | None = None
    as_of: date | None = None
    sample_size: int | None = None
    eligible_count: int | None = None
    shortage: int | None = None
    roster: str | None = None  # roster id@version
    source_case: str | None = None  # existing_case: the case only when the reader is a member of it


class WindowBlock(Contract):
    start: UtcDatetime
    end: UtcDatetime
    state: Literal["examined", "incomplete", "not_committed"]
    events: int | None = None  # examined windows only (measured)
    events_observed: int | None = None  # incomplete windows: a lower bound


class SourceCoverage(Contract):
    source_id: str
    status: str  # connected / disconnected / unavailable / not_contacted / unknown, at report time (04D)
    last_success_at: UtcDatetime | None = None
    last_failure_code: str | None = None
    windows: tuple[WindowBlock, ...] = ()


class PolicyBlock(Contract):
    """08B coverage policy of the run: `label` partial or exhaustive with the reasons, or why it is not known."""

    state: Literal["available", "unavailable"]
    reason: str | None = None
    requested: str | None = None
    label: Literal["exhaustive", "partial"] | None = None
    reasons: tuple[str, ...] = ()
    sampled_stages: tuple[str, ...] = ()
    policy_recorded: bool | None = None


class OmittedPeriodBlock(Contract):
    """09C: a period a source (or, with source_id None, every source of the run) did not examine for some subjects."""

    source_id: str | None = None
    start: UtcDatetime
    end: UtcDatetime
    cause: str
    subjects: int


class ReconciliationBlock(Contract):
    """09C reconciliation summary of a run, shown before sign-off (argus.evaluation.reconcile). Counts only."""

    state: Literal["available", "expired", "unavailable"]
    reason: str | None = None
    subject_days: int | None = None
    omitted_subject_days: int | None = None  # None: unknown (expired or unavailable)
    complete_gap_subject_days: int | None = None
    omitted_periods: tuple[OmittedPeriodBlock, ...] = ()
    unresolved_state: str | None = None  # not_applicable / available / unknown
    unresolved_identities: int | None = None
    unresolved_by_reason: tuple[ExclusionCount, ...] = ()
    differences_by_cause: tuple[ExclusionCount, ...] = ()  # aggregate counts against detailed scans in this run
    needs_acknowledgement: bool = True


class RunBlock(Contract):
    job_id: str
    run_id: str
    state: str
    test: bool
    purpose: str
    actor: str
    scope_ref: str
    interval: Interval
    source_ids: tuple[str, ...]
    subject_ids: tuple[str, ...]
    modules: tuple[str, ...]
    analysis_mode: str
    plan_hash: str
    selection: SelectionBlock
    coverage_state: Literal["available", "expired"]
    coverage: tuple[SourceCoverage, ...] = ()
    policy: PolicyBlock
    reconciliation: ReconciliationBlock | None = None  # 09C; None in reports built before it existed


class RefBlock(Contract):
    source_id: str
    source_event_id: str | None = None
    raw_locator: str | None = None


class EvidenceItem(Contract):
    """A cited reference and its state now. live: the run's data and scope are unexpired, so the record can be
    re-read through the run's evidence lookup (not re-read for the report: `checked` False). preserved: an authorized
    excerpt exists (hash and integrity). unresolved: the reference is kept, its content is not."""

    ref: RefBlock
    state: Literal["live", "preserved", "unresolved"]
    checked: bool = False
    reason: str | None = None
    live_until: UtcDatetime | None = None
    evidence_id: str | None = None
    sha256: str | None = None
    intact: bool | None = None
    excerpt: dict[str, Any] | None = None  # preserved excerpt fields (inert text)


class ClaimBlock(Contract):
    text: str
    kind: str
    verification: str
    verification_reason: str | None = None
    refs: tuple[RefBlock, ...] = ()
    count: ClaimCount | None = None


class RemovedClaimBlock(Contract):
    text: str
    by: str
    reason: str
    at: UtcDatetime


class MappingBlock(Contract):
    framework: str
    technique_id: str
    catalog_version: str
    catalog_sha256: str | None = None
    analyst_decision: str
    source: str | None = None
    matched_facts: tuple[str, ...] = ()
    contrary_facts: tuple[str, ...] = ()
    decided_by: str | None = None
    decided_at: UtcDatetime | None = None
    note: str | None = None


class OutcomeBlock(Contract):
    claim: int
    final: str
    reason: str | None = None
    action: str | None = None


class ChallengeBlock(Contract):
    kind: str
    at: UtcDatetime
    analyst: str
    base_version: int
    result_version: int | None = None
    reason: str | None = None
    model_state: str | None = None
    outcomes: tuple[OutcomeBlock, ...] = ()
    decision: str | None = None  # claim decision: "<decision> claim <n>"


class FindingBlock(Contract):
    finding_id: str
    version: int
    job_id: str
    run_id: str
    subject_ref: str | None = None
    period: Interval
    disposition: str
    disposition_by: str | None = None
    disposition_reason: str | None = None
    severity: str | None = None
    evidence_confidence: str | None = None
    novelty: str | None = None
    uncertainty: str
    review_state: str
    model: str | None = None  # provider/model/prompt version of a model-drafted finding
    created_by: str
    created_at: UtcDatetime
    claims: tuple[ClaimBlock, ...] = ()
    contrary: tuple[ClaimBlock, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    removed_claims: tuple[RemovedClaimBlock, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    mappings: tuple[MappingBlock, ...] = ()
    challenges: tuple[ChallengeBlock, ...] = ()


class AlertItem(Contract):
    alert_id: str
    job_id: str
    status: str
    mode: str
    origin: str
    rule_ref: str | None = None
    finding_id: str | None = None
    subject_ref: str | None = None
    period: Interval
    reason: str
    author: str
    evidence: int


class NoteBlock(Contract):
    note_id: int
    author: str
    created_at: UtcDatetime
    text: str
    corrects: int | None = None


class SignOff(Contract):
    reviewer_id: str
    reviewer: str
    signed_at: UtcDatetime
    statement: str
    version: int
    reconciliation_acknowledged: bool = False  # 09C: the reviewer acknowledged omitted periods and identities


class SourceTotals(Contract):
    job_id: str
    source_id: str
    windows_examined: int
    windows_incomplete: int
    windows_not_committed: int
    events_examined: int | None  # None: an examined window has no measured count
    events_observed_incomplete: int  # lower bound from incomplete windows


class Totals(Contract):
    runs: int
    sources: int
    findings: int
    claims: int
    removed_claims: int
    contrary_items: int  # contrary claims + missing-evidence items + mapping contrary facts
    event_refs: int
    evidence_live: int
    evidence_preserved: int
    evidence_unresolved: int
    mappings: int
    mappings_accepted: int
    challenges: int
    alerts: int
    alerts_by_status: dict[str, int]
    notes: int
    windows_gap: int  # incomplete + not committed windows across runs and sources
    events_examined: int | None
    per_source: tuple[SourceTotals, ...]


class ReportModel(Contract):
    kind: Literal["report/1"] = REPORT_KIND
    scope: ReportScope
    generated_at: UtcDatetime
    generated_by: str
    redaction: Redaction = Redaction()
    case: CaseBlock
    period: PeriodBlock | None = None  # None: no run in scope
    runs: tuple[RunBlock, ...] = ()
    findings: tuple[FindingBlock, ...] = ()
    alerts: tuple[AlertItem, ...] = ()
    notes: tuple[NoteBlock, ...] = ()
    recommendations: str | None = None
    totals: Totals
    sign_off: SignOff | None = None
    pseudonyms: tuple[str, ...] = Field(default=(), description="labels used for redacted values, never the values")


# Totals ------------------------------------------------------------------------------------------------------

class TotalsMismatch(ValueError):
    def __init__(self, fields: tuple[str, ...]):
        super().__init__("stored report totals do not match the components: " + ", ".join(fields))
        self.fields = fields


def source_totals(job_id: str, c: SourceCoverage) -> SourceTotals:
    states = Counter(w.state for w in c.windows)
    examined = [w.events for w in c.windows if w.state == "examined"]
    return SourceTotals(job_id=job_id, source_id=c.source_id, windows_examined=states["examined"],
                        windows_incomplete=states["incomplete"], windows_not_committed=states["not_committed"],
                        events_examined=None if any(e is None for e in examined) else sum(examined),
                        events_observed_incomplete=sum(w.events_observed or 0 for w in c.windows
                                                       if w.state == "incomplete"))


def compute_totals(m: ReportModel) -> Totals:
    per = tuple(source_totals(r.job_id, c) for r in m.runs for c in r.coverage)
    evidence = Counter(e.state for f in m.findings for e in f.evidence)
    known = [p.events_examined for p in per]
    return Totals(
        runs=len(m.runs), sources=len({s for r in m.runs for s in r.source_ids}), findings=len(m.findings),
        claims=sum(len(f.claims) for f in m.findings), removed_claims=sum(len(f.removed_claims) for f in m.findings),
        contrary_items=sum(len(f.contrary) + len(f.missing_evidence) + sum(len(x.contrary_facts) for x in f.mappings)
                           for f in m.findings),
        event_refs=sum(len(f.evidence) for f in m.findings), evidence_live=evidence["live"],
        evidence_preserved=evidence["preserved"], evidence_unresolved=evidence["unresolved"],
        mappings=sum(len(f.mappings) for f in m.findings),
        mappings_accepted=sum(1 for f in m.findings for x in f.mappings if x.analyst_decision == "accepted"),
        challenges=sum(len(f.challenges) for f in m.findings), alerts=len(m.alerts),
        alerts_by_status=dict(sorted(Counter(a.status for a in m.alerts).items())), notes=len(m.notes),
        windows_gap=sum(p.windows_incomplete + p.windows_not_committed for p in per),
        events_examined=None if any(k is None for k in known) else sum(known), per_source=per)


def verified_totals(m: ReportModel) -> Totals:
    """The recomputed totals; raises TotalsMismatch when the stored ones differ."""
    fresh = compute_totals(m)
    stored, now = m.totals.model_dump(), fresh.model_dump()
    bad = tuple(k for k in now if stored.get(k) != now[k])
    if bad:
        raise TotalsMismatch(bad)
    return fresh


def with_totals(m: ReportModel) -> ReportModel:
    return m.model_copy(update={"totals": compute_totals(m)})


# Hashes ------------------------------------------------------------------------------------------------------

def canonical(data: object) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256(text: str | bytes) -> str:
    return hashlib.sha256(text.encode("utf-8") if isinstance(text, str) else text).hexdigest()


def model_json(m: ReportModel) -> str:
    return canonical(m.model_dump(mode="json"))


def content_sha256(m: ReportModel) -> str:
    """Hash of what a reviewer signs: the content, not who generated it when (nor the sign-off itself)."""
    return sha256(canonical(m.model_dump(mode="json", exclude={"generated_at", "generated_by", "sign_off"})))


# Redaction ---------------------------------------------------------------------------------------------------

_REF_KEYS = ("source_event_id", "raw_locator")
_EXCERPT_TEXT = ("subject_ref", "device_ref", "action", "resource", "outcome", "process_name")


# Structural fields (enumerations, times, hashes) are never text that could carry an excluded value; scrubbing
# them could only corrupt the model.
_STRUCTURAL = frozenset({
    "kind", "state", "status", "mode", "origin", "verification", "analyst_decision", "disposition", "final",
    "action", "profile", "exclude", "basis", "coverage_state", "outcome", "framework", "review_state", "severity",
    "evidence_confidence", "novelty", "analysis_mode", "label", "requested", "start", "end", "at", "as_of",
    "generated_at", "signed_at", "created_at", "decided_at", "outcome_at", "last_success_at", "live_until",
    "sha256", "catalog_sha256", "plan_hash", "timestamp"})


def _walk(node: Any, fn, key: str | None = None) -> Any:
    if isinstance(node, dict):
        return {k: _walk(v, fn, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk(v, fn, key) for v in node]
    return fn(node) if isinstance(node, str) and key not in _STRUCTURAL else node


def _values(m: ReportModel, users: dict[str, str]) -> dict[str, set[str]]:
    """Every value of each excludable category that occurs in the model (structured fields)."""
    subjects: set[str] = set()
    locators: set[str] = set()
    excerpt: set[str] = set()
    for r in m.runs:
        subjects.update(r.subject_ids)
    refs = []
    for f in m.findings:
        if f.subject_ref:
            subjects.add(f.subject_ref)
        for c in (*f.claims, *f.contrary):
            refs.extend(c.refs)
            if c.count and c.count.subject:
                subjects.add(c.count.subject)
        for e in f.evidence:
            refs.append(e.ref)
            if e.excerpt:
                for k in _EXCERPT_TEXT:
                    v = e.excerpt.get(k)
                    if isinstance(v, str) and v:
                        (subjects if k == "subject_ref" else excerpt).add(v)
    for a in m.alerts:
        if a.subject_ref:
            subjects.add(a.subject_ref)
    for ref in refs:
        locators.update(v for k in _REF_KEYS if (v := getattr(ref, k)))
    names = {v for v in users.values() if v} | {k for k in users if k}
    return {"subjects": subjects, "locators": locators, "excerpts": excerpt, "user_names": names}


def redact(m: ReportModel, r: Redaction, users: dict[str, str]) -> ReportModel:
    """Apply the redaction to the model. `users`: user id -> name of every account the model may name (ids and
    names are both replaced). Values are replaced longest first wherever they occur, then structured fields of the
    excluded categories are cleared; the result lists only the labels used."""
    if not r.exclude:
        return m.model_copy(update={"redaction": r})
    data = m.model_dump(mode="json")
    found = _values(m, users)
    replace: dict[str, str] = {}
    labels: list[str] = []
    if "subjects" in r.exclude:
        for i, v in enumerate(sorted(found["subjects"]), 1):
            replace[v] = f"[subject {i}]"
        labels += sorted(set(replace.values()))
    if "user_names" in r.exclude:
        names = sorted({users.get(k, k) for k in users})
        index = {n: i for i, n in enumerate(names, 1)}
        for uid, name in users.items():
            replace[name] = replace[uid] = f"[user {index[name]}]"
        labels.append("[user n]")
    if "locators" in r.exclude:
        replace.update({v: "[locator removed]" for v in found["locators"]})
    if "excerpts" in r.exclude:
        replace.update({v: "[excerpt removed]" for v in found["excerpts"]})
    keys = sorted((k for k in replace if k), key=len, reverse=True)

    def scrub(s: str) -> str:
        for k in keys:
            if k in s:
                s = s.replace(k, replace[k])
        return s

    data = _walk(data, scrub)
    if "locators" in r.exclude:
        data = _clear_keys(data, set(_REF_KEYS))
    if "excerpts" in r.exclude:
        for f in data["findings"]:
            for e in f["evidence"]:
                e["excerpt"] = None
    if "notes" in r.exclude:
        data["notes"] = []
    if "recommendations" in r.exclude:
        data["recommendations"] = None
    data["redaction"] = r.model_dump(mode="json")
    data["pseudonyms"] = sorted(set(labels))
    out = ReportModel.model_validate(data)
    return out.model_copy(update={"totals": compute_totals(out)})


def _clear_keys(node: Any, keys: set[str]) -> Any:
    if isinstance(node, dict):
        return {k: (None if k in keys else _clear_keys(v, keys)) for k, v in node.items()}
    if isinstance(node, list):
        return [_clear_keys(v, keys) for v in node]
    return node
