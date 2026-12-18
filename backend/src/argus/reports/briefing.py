"""Scoped briefings (17C): a short view of the same approved, already redacted report model.

The briefing covers the report's own scope (case, run or finding) and carries the header facts, the recomputed
summary counts, each finding's key facts (disposition, ratings, active claims as text, counts of contrary items and
evidence states) and the coverage limits; evidence detail, excerpts, mappings and challenges stay in the full report.
It reads only the model and `verified_totals`, so every count reconciles with the full report in every format.
"""

from collections import Counter
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter

from argus.contracts import UtcDatetime

from .model import ReportModel, Totals
from .render import DRAFT_BANNER, Row, value_text

BRIEFING_NOTE = "A briefing: the full report holds every claim reference, evidence item, mapping and window."
SUMMARY = ("runs", "sources", "findings", "claims", "contrary_items", "event_refs", "evidence_unresolved", "alerts",
           "windows_gap", "events_examined")
_LABELS = {"runs": "Runs", "sources": "Sources", "findings": "Findings", "claims": "Claims",
           "contrary_items": "Contrary and missing items", "event_refs": "Evidence references",
           "evidence_unresolved": "Evidence unresolved", "alerts": "Alerts", "windows_gap": "Coverage gap windows",
           "events_examined": "Events examined"}


def coverage_limits(m: ReportModel, t: Totals) -> list[str]:
    """What the report could not see, stated from the model; nothing is inferred beyond it."""
    out: list[str] = []
    if not m.runs:
        out.append("No run in scope: no source coverage to report.")
    per = {(p.job_id, p.source_id): p for p in t.per_source}
    for r in m.runs:
        p = r.policy
        if p.state != "available":
            out.append(f"Run {r.run_id}: coverage label unknown ({p.reason})")
        elif p.label != "exhaustive":
            out.append(f"Run {r.run_id}: coverage {p.label}" + (f" ({value_text(p.reasons)})" if p.reasons else ""))
        if r.coverage_state == "expired":
            out.append(f"Run {r.run_id}: window coverage expired with the run's checkpoints; counts are unknown.")
        for c in r.coverage:
            st = per[(r.job_id, c.source_id)]
            if c.status != "connected":
                out.append(f"Run {r.run_id} source {c.source_id}: status now {c.status}")
            if st.windows_incomplete or st.windows_not_committed:
                out.append(f"Run {r.run_id} source {c.source_id}: {st.windows_incomplete} incomplete and "
                           f"{st.windows_not_committed} not committed windows")
            if st.events_examined is None:
                out.append(f"Run {r.run_id} source {c.source_id}: events examined unknown")
    if t.evidence_unresolved:
        out.append(f"{t.evidence_unresolved} evidence references unresolved")
    return out


def _json_time(v: datetime) -> str:
    return TypeAdapter(UtcDatetime).dump_python(v, mode="json")


def data(m: ReportModel, t: Totals) -> dict[str, Any]:
    """The briefing as plain JSON-ready data (times as in the model's JSON)."""
    findings = []
    for f in m.findings:
        states = Counter(e.state for e in f.evidence)
        findings.append({
            "finding_id": f.finding_id, "version": f.version, "job_id": f.job_id, "subject_ref": f.subject_ref,
            "period": f.period.model_dump(mode="json"),
            "disposition": f.disposition, "severity": f.severity, "evidence_confidence": f.evidence_confidence,
            "uncertainty": f.uncertainty, "claims": [c.text for c in f.claims],
            "contrary_items": len(f.contrary) + len(f.missing_evidence) + sum(len(x.contrary_facts)
                                                                              for x in f.mappings),
            "evidence": {s: states[s] for s in ("live", "preserved", "unresolved")}})
    return {
        "case_id": m.case.case_id, "title": m.case.title, "outcome": m.case.outcome,
        "scope": m.scope.model_dump(mode="json"),
        "period": m.period.model_dump(mode="json") if m.period else None,
        "generated_at": _json_time(m.generated_at), "generated_by": m.generated_by,
        "redaction": m.redaction.model_dump(mode="json"),
        "sign_off": m.sign_off.model_dump(mode="json", exclude={"reviewer_id"}) if m.sign_off else None,
        "summary": {k: getattr(t, k) for k in SUMMARY},
        "findings": findings, "coverage_limits": coverage_limits(m, t),
        "recommendations": None if "recommendations" in m.redaction.exclude else m.recommendations,
        "pseudonyms": list(m.pseudonyms)}


def _scope_text(m: ReportModel) -> str:
    return m.scope.kind + (f" {m.scope.job_id}" if m.scope.job_id else "") + (
        f" finding {m.scope.finding_id}" if m.scope.finding_id else "")


def outline(m: ReportModel, b: dict[str, Any], draft: bool) -> Iterator[Row]:
    """Rows for the document formats (Markdown, HTML, DOCX, PDF), in the full report's row vocabulary."""
    yield ("h", 1, f"Briefing: {m.case.title}")
    if draft:
        yield ("p", DRAFT_BANNER)
    yield ("p", BRIEFING_NOTE)
    yield ("kv", "Case", m.case.case_id)
    yield ("kv", "Scope", _scope_text(m))
    yield ("kv", "Case outcome", m.case.outcome)
    yield ("kv", "Generated", f"{value_text(m.generated_at)} by {m.generated_by}")
    yield ("kv", "Redaction", m.redaction.profile + (f" (excluded: {value_text(m.redaction.exclude)})"
                                                     if m.redaction.exclude else " (nothing excluded)"))
    if m.period:
        yield ("kv", "Period", f"{value_text(m.period.start)} to {value_text(m.period.end)} ({m.period.basis})")
    else:
        yield ("kv", "Period", "no run in scope")
    yield ("kv", "Sign-off", f"version {m.sign_off.version} by {m.sign_off.reviewer} at "
           f"{value_text(m.sign_off.signed_at)}" if m.sign_off else "not signed off")

    yield ("h", 2, "Summary (recomputed from this report)")
    for k, v in b["summary"].items():
        yield ("kv", _LABELS[k], value_text(v))

    yield ("h", 2, "Findings")
    if not m.findings:
        yield ("p", "No finding in scope. A review with zero findings is a valid result.")
    for x, f in zip(m.findings, b["findings"], strict=True):
        yield ("h", 3, f"Finding {f['finding_id']} version {f['version']}")
        for label, v in (("Subject", f["subject_ref"]),
                         ("Period", f"{value_text(x.period.start)} to {value_text(x.period.end)}"),
                         ("Disposition", f["disposition"]), ("Severity", f["severity"]),
                         ("Evidence confidence", f["evidence_confidence"]), ("Uncertainty", f["uncertainty"]),
                         ("Contrary and missing items", f["contrary_items"]), ("Evidence states", f["evidence"])):
            yield ("kv", label, value_text(v))
        if not f["claims"]:
            yield ("p", "No active claim.")
        for i, text in enumerate(f["claims"]):
            yield ("li", f"[{i}] {text}")

    yield ("h", 2, "Coverage limits")
    if not b["coverage_limits"]:
        yield ("p", "No coverage limit recorded.")
    for x in b["coverage_limits"]:
        yield ("li", x)

    yield ("h", 2, "Recommendations")
    if "recommendations" in m.redaction.exclude:
        yield ("p", "Excluded by the redaction profile.")
    else:
        yield ("p", m.recommendations or "None entered.")
    if m.pseudonyms:
        yield ("p", "Labels in brackets replace redacted values: " + ", ".join(m.pseudonyms) + ".")


def table(m: ReportModel, b: dict[str, Any], draft: bool) -> Iterator[tuple[str, str, str, Any]]:
    """Long-form rows for CSV and XLSX."""
    if draft:
        yield ("draft", "", "notice", DRAFT_BANNER)
    cid = m.case.case_id
    for k in ("case_id", "title", "outcome", "generated_by"):
        yield ("briefing", cid, k, b[k])
    yield ("briefing", cid, "generated_at", m.generated_at)
    yield ("briefing", cid, "scope", m.scope.key)
    yield ("briefing", cid, "redaction", m.redaction.profile)
    yield ("briefing", cid, "excluded", m.redaction.exclude)
    if m.period:
        yield ("briefing", cid, "period_start", m.period.start)
        yield ("briefing", cid, "period_end", m.period.end)
    for k, v in b["summary"].items():
        yield ("summary", "", k, v)
    for x, f in zip(m.findings, b["findings"], strict=True):
        fid = f"{f['finding_id']}@{f['version']}"
        for k in ("job_id", "subject_ref", "disposition", "severity", "evidence_confidence", "uncertainty",
                  "contrary_items"):
            yield ("finding", fid, k, f[k])
        yield ("finding", fid, "period_start", x.period.start)
        yield ("finding", fid, "period_end", x.period.end)
        for s, n in f["evidence"].items():
            yield ("finding", fid, f"evidence_{s}", n)
        for i, text in enumerate(f["claims"]):
            yield ("claim", f"{fid}#{i}", "text", text)
    for i, x in enumerate(b["coverage_limits"]):
        yield ("coverage_limit", str(i), "limit", x)
    if "recommendations" not in m.redaction.exclude:
        yield ("recommendations", "", "text", m.recommendations)
    if m.sign_off:
        for k in ("reviewer", "signed_at", "version", "statement"):
            yield ("sign_off", "", k, getattr(m.sign_off, k))
