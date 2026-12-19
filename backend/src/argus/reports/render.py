"""Markdown, HTML and CSV renderers of the approved report model (17B).

Every renderer reads only the (already redacted) model and the totals recomputed from it (`verified_totals`), and is
deterministic: the same model gives the same bytes, so a stored hash can be checked by rendering again.

- Markdown: every text value is escaped (Markdown punctuation backslash-escaped, `<`, `>` and `&` as entities, line
  breaks kept as escaped lines); the renderer writes no links, images or raw HTML of its own.
- HTML: a standalone document; every value through `html.escape`; no script, no external resource, no link; a
  strict Content-Security-Policy meta (default-src 'none', the one inline style allowed by hash).
- CSV: long form (section, item, field, value); a cell starting with = + - @ tab or carriage return (after any
  leading spaces) is prefixed with a single quote so spreadsheets never evaluate it; every cell is quoted and
  quotes are doubled.
"""

import base64
import csv
import hashlib
import html
import io
import re
from collections.abc import Iterable, Iterator
from typing import Any, Literal

from .model import ReportModel, Totals, verified_totals

Format = Literal["md", "html", "csv"]
FORMATS: tuple[Format, ...] = ("md", "html", "csv")
CONTENT_TYPES = {"md": "text/markdown; charset=utf-8", "html": "text/html; charset=utf-8",
                 "csv": "text/csv; charset=utf-8"}

DRAFT_BANNER = "DRAFT: not signed off. Built from the case as it is now; it may change."

# Rows of the document: ("h", level, text) heading, ("kv", label, value), ("li", text), ("p", text).
Row = tuple


def value_text(v: Any) -> str:
    if v is None:
        return "unknown"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (list, tuple)):
        return ", ".join(value_text(x) for x in v) if v else "none"
    if isinstance(v, dict):
        return ", ".join(f"{k}: {value_text(x)}" for k, x in v.items()) if v else "none"
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def _ref(r) -> str:
    parts = [r.source_id]
    if r.source_event_id:
        parts.append(f"event {r.source_event_id}")
    if r.raw_locator:
        parts.append(f"locator {r.raw_locator}")
    return " / ".join(parts)


def doc_rows(m: ReportModel, t: Totals, draft: bool) -> Iterator[Row]:
    """The document outline shared by Markdown and HTML."""
    yield ("h", 1, f"Investigation report: {m.case.title}")
    if draft:
        yield ("p", DRAFT_BANNER)
    yield ("kv", "Case", m.case.case_id)
    yield ("kv", "Scope", m.scope.kind + (f" {m.scope.job_id}" if m.scope.job_id else "")
           + (f" finding {m.scope.finding_id}" if m.scope.finding_id else ""))
    yield ("kv", "Case outcome", m.case.outcome + (f" ({m.case.outcome_note})" if m.case.outcome_note else ""))
    yield ("kv", "Case owner", m.case.owner)
    yield ("kv", "Generated", f"{value_text(m.generated_at)} by {m.generated_by}")
    yield ("kv", "Redaction", m.redaction.profile + (f" (excluded: {value_text(m.redaction.exclude)})"
                                                     if m.redaction.exclude else " (nothing excluded)"))
    if m.period:
        yield ("kv", "Period", f"{value_text(m.period.start)} to {value_text(m.period.end)} ({m.period.basis})")
    else:
        yield ("kv", "Period", "no run in scope")

    yield ("h", 2, "Totals (recomputed from this report)")
    for label, v in (("Runs", t.runs), ("Sources", t.sources), ("Findings", t.findings), ("Claims", t.claims),
                     ("Removed claims", t.removed_claims), ("Contrary and missing items", t.contrary_items),
                     ("Evidence references", t.event_refs), ("Evidence live", t.evidence_live),
                     ("Evidence preserved", t.evidence_preserved), ("Evidence unresolved", t.evidence_unresolved),
                     ("Framework mappings", t.mappings), ("Mappings accepted", t.mappings_accepted),
                     ("Challenges", t.challenges), ("Alerts", t.alerts),
                     ("Alerts by status", t.alerts_by_status), ("Notes", t.notes),
                     ("Coverage gap windows", t.windows_gap), ("Events examined", t.events_examined)):
        yield ("kv", label, value_text(v))

    yield ("h", 2, "Runs, selection and source coverage")
    if not m.runs:
        yield ("p", "No run in scope.")
    per = {(p.job_id, p.source_id): p for p in t.per_source}
    for r in m.runs:
        yield ("h", 3, f"Run {r.run_id} ({r.job_id})")
        for label, v in (("State", r.state), ("Test run", r.test), ("Purpose", r.purpose), ("Launched by", r.actor),
                         ("Approved scope", r.scope_ref), ("Interval", (f"{value_text(r.interval.start)} to "
                                                                       f"{value_text(r.interval.end)}")),
                         ("Sources", r.source_ids), ("Subjects", r.subject_ids), ("Modules", r.modules),
                         ("Analysis mode", r.analysis_mode), ("Plan hash", r.plan_hash)):
            yield ("kv", label, value_text(v))
        s = r.selection
        if s.recorded:
            yield ("kv", "Selection", (f"{s.method} ({s.origin}), submitted {value_text(s.raw_count)}, unique "
                                      f"{value_text(s.unique_count)}, duplicates removed {value_text(s.duplicates_removed)}"))
            if s.exclusions:
                yield ("kv", "Selection exclusions", value_text({e.reason: e.count for e in s.exclusions}))
            if s.method == "random_sample":
                yield ("kv", "Random sample", (f"seed {value_text(s.seed)}, as of {value_text(s.as_of)}, size "
                                              f"{value_text(s.sample_size)}, eligible {value_text(s.eligible_count)}, shortage "
                                              f"{value_text(s.shortage)}, roster {value_text(s.roster)}"))
            if s.source_case:
                yield ("kv", "Selected from case", s.source_case)
        else:
            yield ("kv", "Selection", "no selection record: launched directly for the subjects of the plan")
        p = r.policy
        if p.state == "available":
            yield ("kv", "Coverage label", (f"{p.label} (policy {p.requested}"
                                           f"{'' if p.policy_recorded else ', not yet recorded'})"))
            if p.reasons:
                yield ("kv", "Why partial", value_text(p.reasons))
            if p.sampled_stages:
                yield ("kv", "Sampled stages", value_text(p.sampled_stages))
        else:
            yield ("kv", "Coverage label", f"unknown ({p.reason})")
        if r.coverage_state == "expired":
            yield ("p", "Window coverage expired with the run's checkpoints; counts are unknown.")
        for c in r.coverage:
            st = per[(r.job_id, c.source_id)]
            yield ("kv", f"Source {c.source_id}",
                   f"status now {c.status}, last success {value_text(c.last_success_at)}"
                   + (f", last failure {c.last_failure_code}" if c.last_failure_code else "")
                   + f"; windows examined {st.windows_examined}, incomplete {st.windows_incomplete}, not committed "
                     f"{st.windows_not_committed}; events examined {value_text(st.events_examined)}"
                   + (f", at least {st.events_observed_incomplete} more in incomplete windows"
                      if st.windows_incomplete else ""))
            for w in c.windows:
                if w.state != "examined":
                    yield ("li", f"Gap {c.source_id}: {value_text(w.start)} to {value_text(w.end)} {w.state}"
                           + (f" (at least {w.events_observed} events observed)" if w.events_observed else ""))

    yield ("h", 2, "Findings")
    if not m.findings:
        yield ("p", "No finding in scope. A review with zero findings is a valid result.")
    for f in m.findings:
        yield ("h", 3, f"Finding {f.finding_id} version {f.version}")
        for label, v in (("Run", f"{f.run_id} ({f.job_id})"), ("Subject", f.subject_ref),
                         ("Period", f"{value_text(f.period.start)} to {value_text(f.period.end)}"),
                         ("Disposition", f.disposition + (f" by {f.disposition_by}" if f.disposition_by else "")
                          + (f": {f.disposition_reason}" if f.disposition_reason else "")),
                         ("Severity", f.severity), ("Evidence confidence", f.evidence_confidence),
                         ("Novelty", f.novelty), ("Uncertainty", f.uncertainty), ("Model review", f.review_state),
                         ("Model", f.model), ("Selected by", f"{f.created_by} at {value_text(f.created_at)}")):
            yield ("kv", label, value_text(v))
        yield ("h", 4, "Claims")
        if not f.claims:
            yield ("p", "No active claim.")
        for i, c in enumerate(f.claims):
            yield ("li", f"[{i}] {c.kind}, {c.verification}"
                   + (f" ({c.verification_reason})" if c.verification_reason else "") + f": {c.text}"
                   + (f"; cites {'; '.join(_ref(x) for x in c.refs)}" if c.refs else "")
                   + (f"; count {c.count.events} events on {c.count.source_id}" if c.count else ""))
        yield ("h", 4, "Contrary facts, alternatives and missing evidence")
        if not (f.contrary or f.missing_evidence or f.removed_claims or any(x.contrary_facts for x in f.mappings)):
            yield ("p", "None recorded.")
        for c in f.contrary:
            yield ("li", f"Contrary ({c.kind}): {c.text}")
        for x in f.missing_evidence:
            yield ("li", f"Missing evidence: {x}")
        for x in f.removed_claims:
            yield ("li", f"Removed claim ({x.by}, {x.reason}, {value_text(x.at)}): {x.text}")
        for x in f.mappings:
            for fact in x.contrary_facts:
                yield ("li", f"Contrary to {x.framework} {x.technique_id}: {fact}")
        yield ("h", 4, "Evidence")
        for e in f.evidence:
            text = f"{_ref(e.ref)}: {e.state}"
            if e.state == "live":
                text += f" (re-readable until {value_text(e.live_until)}; not re-read for this report)"
            elif e.state == "preserved":
                text += f" (excerpt {e.evidence_id}, sha256 {e.sha256}, intact {value_text(e.intact)})"
            else:
                text += f" ({e.reason})"
            if e.excerpt:
                text += f"; excerpt: {value_text({k: v for k, v in e.excerpt.items() if v is not None})}"
            yield ("li", text)
        yield ("h", 4, "Framework mappings")
        if not f.mappings:
            yield ("p", "None.")
        for x in f.mappings:
            yield ("li", f"{x.framework} {x.technique_id}: {x.analyst_decision} (catalog {x.catalog_version}, "
                         f"sha256 {value_text(x.catalog_sha256)}, source {value_text(x.source)})"
                   + (f", decided by {x.decided_by} at {value_text(x.decided_at)}" if x.decided_by else "")
                   + (f"; matched {value_text(x.matched_facts)}" if x.matched_facts else "")
                   + (f"; note: {x.note}" if x.note else ""))
        yield ("h", 4, "Challenges and verdicts")
        if not f.challenges:
            yield ("p", "Not challenged.")
        for x in f.challenges:
            outcomes = "; ".join(f"claim {o.claim} {o.final}" + (f" ({o.reason})" if o.reason else "")
                                 for o in x.outcomes)
            yield ("li", f"{x.kind} by {x.analyst} at {value_text(x.at)} on version {x.base_version}"
                   + (f" -> version {x.result_version}" if x.result_version else "")
                   + (f"; model {x.model_state}" if x.model_state else "")
                   + (f"; {outcomes}" if outcomes else "") + (f"; {x.decision}" if x.decision else "")
                   + (f"; reason: {x.reason}" if x.reason else ""))

    yield ("h", 2, "Alerts")
    if not m.alerts:
        yield ("p", "No alert in scope.")
    for a in m.alerts:
        yield ("li", f"{a.alert_id}: {a.status}, {a.mode}, {a.origin}" + (f" rule {a.rule_ref}" if a.rule_ref else "")
               + f", subject {value_text(a.subject_ref)}, {value_text(a.period.start)} to {value_text(a.period.end)}, "
                 f"{a.evidence} references" + (f", finding {a.finding_id}" if a.finding_id else "")
               + f", raised by {a.author}: {a.reason}")

    yield ("h", 2, "Case notes")
    if "notes" in m.redaction.exclude:
        yield ("p", "Excluded by the redaction profile.")
    elif not m.notes:
        yield ("p", "No notes.")
    for n in m.notes:
        yield ("li", f"[{n.note_id}] {n.author}, {value_text(n.created_at)}"
               + (f" (corrects {n.corrects})" if n.corrects else "") + f": {n.text}")

    yield ("h", 2, "Recommendations")
    if "recommendations" in m.redaction.exclude:
        yield ("p", "Excluded by the redaction profile.")
    else:
        yield ("p", m.recommendations or "None entered.")

    yield ("h", 2, "Reviewer sign-off")
    if m.sign_off:
        yield ("kv", "Reviewer", m.sign_off.reviewer)
        yield ("kv", "Signed", value_text(m.sign_off.signed_at))
        yield ("kv", "Report version", str(m.sign_off.version))
        yield ("p", m.sign_off.statement)
    else:
        yield ("p", "Not signed off.")
    if m.pseudonyms:
        yield ("p", "Labels in brackets replace redacted values: " + ", ".join(m.pseudonyms) + ".")


# Markdown ----------------------------------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~:])")
_NEWLINES = re.compile(r"\r\n|\r|\n| | ")
_CONTROL = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f]")


def md_escape(text: str) -> str:
    """One inline-safe line or several: Markdown punctuation escaped, angle brackets and ampersands as entities."""
    text = _CONTROL.sub("", text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    lines = [_MD_SPECIAL.sub(r"\\\1", line) for line in _NEWLINES.split(text)]
    return "  \n".join(lines) if len(lines) > 1 else lines[0]


def render_md(m: ReportModel, draft: bool = False) -> str:
    return md_outline(doc_rows(m, verified_totals(m), draft))


def md_outline(rows: Iterable[Row]) -> str:
    out = []
    for row in rows:
        if row[0] == "h":
            out.append(f"\n{'#' * row[1]} {md_escape(row[2])}\n")
        elif row[0] == "kv":
            out.append(f"- **{md_escape(row[1])}:** {md_escape(row[2])}")
        elif row[0] == "li":
            out.append(f"- {md_escape(row[1])}")
        else:
            out.append(f"\n{md_escape(row[1])}\n")
    return "\n".join(out).strip() + "\n"


# HTML --------------------------------------------------------------------------------------------------------

_STYLE = ("body{font-family:system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;line-height:1.45}"
          "dt{font-weight:600}dd{margin:0 0 .4rem 1rem}li{margin:.2rem 0;white-space:pre-wrap;word-break:break-word}"
          "p{white-space:pre-wrap;word-break:break-word}.draft{border:2px solid #a40;padding:.5rem}")
_STYLE_HASH = base64.b64encode(hashlib.sha256(_STYLE.encode()).digest()).decode()
# Embedded in the document. frame-ancestors is left out: browsers ignore it in a <meta> (and log an error).
META_CSP = (f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; img-src 'none'; script-src 'none'; "
            "base-uri 'none'; form-action 'none'")
# Sent as the HTTP header of HTML downloads, where frame-ancestors applies.
CSP = f"{META_CSP}; frame-ancestors 'none'"


def _h(text: str) -> str:
    return html.escape(_CONTROL.sub("", text), quote=True)


def render_html(m: ReportModel, draft: bool = False) -> str:
    return html_outline(doc_rows(m, verified_totals(m), draft), f"Investigation report: {m.case.title}")


def html_outline(rows: Iterable[Row], title: str) -> str:
    body: list[str] = []
    open_list: str | None = None

    def close() -> None:
        nonlocal open_list
        if open_list:
            body.append(f"</{open_list}>")
            open_list = None

    def need(tag: str) -> None:
        nonlocal open_list
        if open_list != tag:
            close()
            body.append(f"<{tag}>")
            open_list = tag

    for row in rows:
        if row[0] == "h":
            close()
            body.append(f"<h{row[1]}>{_h(row[2])}</h{row[1]}>")
        elif row[0] == "kv":
            need("dl")
            body.append(f"<dt>{_h(row[1])}</dt><dd>{_h(row[2])}</dd>")
        elif row[0] == "li":
            need("ul")
            body.append(f"<li>{_h(row[1])}</li>")
        else:
            close()
            cls = ' class="draft"' if row[1] == DRAFT_BANNER else ""
            body.append(f"<p{cls}>{_h(row[1])}</p>")
    close()
    title = _h(title)
    return ("<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{META_CSP}\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            f"<title>{title}</title><style>{_STYLE}</style></head><body>\n" + "\n".join(body) + "\n</body></html>\n")


# CSV ---------------------------------------------------------------------------------------------------------

_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> str:
    """A cell value spreadsheets never evaluate: a leading formula character (after any spaces) gets a quote."""
    text = _CONTROL.sub("", value_text(value) if not isinstance(value, str) else value)
    stripped = text.lstrip(" ")
    if text.startswith(_FORMULA) or stripped.startswith(_FORMULA):
        return "'" + text
    return text


def _csv_rows(m: ReportModel, t: Totals) -> Iterator[tuple[str, str, str, Any]]:
    yield ("report", m.case.case_id, "title", m.case.title)
    yield ("report", m.case.case_id, "scope", m.scope.key)
    yield ("report", m.case.case_id, "outcome", m.case.outcome)
    yield ("report", m.case.case_id, "generated_at", m.generated_at)
    yield ("report", m.case.case_id, "generated_by", m.generated_by)
    yield ("report", m.case.case_id, "redaction", m.redaction.profile)
    yield ("report", m.case.case_id, "excluded", m.redaction.exclude)
    if m.period:
        yield ("report", m.case.case_id, "period_start", m.period.start)
        yield ("report", m.case.case_id, "period_end", m.period.end)
    for k, v in t.model_dump(exclude={"per_source"}).items():
        yield ("totals", "", k, v)
    for p in t.per_source:
        for k, v in p.model_dump(exclude={"job_id", "source_id"}).items():
            yield ("source_totals", f"{p.job_id}/{p.source_id}", k, v)
    for r in m.runs:
        for k in ("run_id", "state", "test", "purpose", "actor", "scope_ref", "source_ids", "subject_ids",
                  "modules", "analysis_mode", "plan_hash"):
            yield ("run", r.job_id, k, getattr(r, k))
        yield ("run", r.job_id, "interval_start", r.interval.start)
        yield ("run", r.job_id, "interval_end", r.interval.end)
        for k, v in r.selection.model_dump(exclude={"exclusions"}).items():
            yield ("selection", r.job_id, k, v)
        for e in r.selection.exclusions:
            yield ("selection_exclusion", r.job_id, e.reason, e.count)
        for k, v in r.policy.model_dump().items():
            yield ("coverage_policy", r.job_id, k, v)
        for c in r.coverage:
            yield ("source_status", f"{r.job_id}/{c.source_id}", "status", c.status)
            yield ("source_status", f"{r.job_id}/{c.source_id}", "last_success_at", c.last_success_at)
            yield ("source_status", f"{r.job_id}/{c.source_id}", "last_failure_code", c.last_failure_code)
            for w in c.windows:
                yield ("window", f"{r.job_id}/{c.source_id}/{value_text(w.start)}", w.state,
                       w.events if w.state == "examined" else w.events_observed)
    for f in m.findings:
        fid = f"{f.finding_id}@{f.version}"
        for k in ("job_id", "run_id", "subject_ref", "disposition", "disposition_by", "disposition_reason",
                  "severity", "evidence_confidence", "novelty", "uncertainty", "review_state", "model", "created_by",
                  "created_at"):
            yield ("finding", fid, k, getattr(f, k))
        yield ("finding", fid, "period_start", f.period.start)
        yield ("finding", fid, "period_end", f.period.end)
        for i, c in enumerate(f.claims):
            yield ("claim", f"{fid}#{i}", f"{c.kind}/{c.verification}", c.text)
            for x in c.refs:
                yield ("claim_ref", f"{fid}#{i}", "ref", _ref(x))
        for c in f.contrary:
            yield ("contrary", fid, c.kind, c.text)
        for x in f.missing_evidence:
            yield ("missing_evidence", fid, "item", x)
        for x in f.removed_claims:
            yield ("removed_claim", fid, f"{x.by}/{x.reason}", x.text)
        for e in f.evidence:
            yield ("evidence", fid, e.state, _ref(e.ref))
            if e.state == "preserved":
                yield ("evidence_preserved", fid, e.evidence_id or "", f"sha256 {e.sha256}, intact {value_text(e.intact)}")
            elif e.reason:
                yield ("evidence_reason", fid, _ref(e.ref), e.reason)
            for k, v in (e.excerpt or {}).items():
                if v is not None:
                    yield ("excerpt", f"{fid}/{e.evidence_id}", k, v)
        for x in f.mappings:
            yield ("mapping", fid, f"{x.framework} {x.technique_id}",
                   f"{x.analyst_decision}; catalog {x.catalog_version}; sha256 {value_text(x.catalog_sha256)}")
            for fact in x.contrary_facts:
                yield ("mapping_contrary", fid, x.technique_id, fact)
        for x in f.challenges:
            yield ("challenge", fid, f"{x.kind}@{value_text(x.at)}",
                   "; ".join(f"claim {o.claim} {o.final}" for o in x.outcomes) or (x.decision or x.reason or ""))
    for a in m.alerts:
        for k in ("job_id", "status", "mode", "origin", "rule_ref", "finding_id", "subject_ref", "reason", "author",
                  "evidence"):
            yield ("alert", a.alert_id, k, getattr(a, k))
    for n in m.notes:
        yield ("note", str(n.note_id), f"{n.author} {value_text(n.created_at)}", n.text)
    if "recommendations" not in m.redaction.exclude:
        yield ("recommendations", "", "text", m.recommendations)
    if m.sign_off:
        for k, v in m.sign_off.model_dump().items():
            yield ("sign_off", "", k, v)


def table_rows(m: ReportModel, t: Totals, draft: bool) -> Iterator[tuple[str, str, str, Any]]:
    """The long-form rows of the report (CSV, XLSX), the draft notice first."""
    if draft:
        yield ("draft", "", "notice", DRAFT_BANNER)
    yield from _csv_rows(m, t)


TABLE_HEADER = ("section", "item", "field", "value")


def csv_table(rows: Iterable[tuple]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    w.writerow(TABLE_HEADER)
    for row in rows:
        w.writerow(tuple(csv_cell(c) for c in row))
    return buf.getvalue()


def render_csv(m: ReportModel, draft: bool = False) -> str:
    return csv_table(table_rows(m, verified_totals(m), draft))


RENDERERS = {"md": render_md, "html": render_html, "csv": render_csv}


def render(m: ReportModel, fmt: Format, draft: bool = False) -> bytes:
    return RENDERERS[fmt](m, draft).encode("utf-8")
