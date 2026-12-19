"""17B renderers and model rules without the API: escaping, CSV formula prevention, totals recomputed and mismatch
refused, redaction applied to the model. Structural fixtures only (opaque tokens, adversarial markers)."""

import csv
import io
from datetime import UTC, datetime, timedelta

import pytest

from argus.contracts import Interval
from argus.reports import model as rm
from argus.reports.render import (
    CSP,
    META_CSP,
    csv_cell,
    md_escape,
    render,
    render_csv,
    render_html,
    render_md,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EVIL = '<script>alert(1)</script>](javascript:alert(2)) =HYPERLINK("http://x.invalid")'


def model(**over) -> rm.ReportModel:
    iv = Interval(start=T0, end=T0 + timedelta(days=2))
    run = rm.RunBlock(
        job_id="job-1", run_id="run-1", state="complete", test=True, purpose=EVIL, actor="user-a", scope_ref="scope-1",
        interval=iv, source_ids=("src-1",), subject_ids=("subj-a",), modules=("core",), analysis_mode="survey",
        plan_hash="h" * 64, selection=rm.SelectionBlock(recorded=False, method="direct_launch"),
        coverage_state="available", policy=rm.PolicyBlock(state="unavailable", reason="module_unavailable"),
        coverage=(rm.SourceCoverage(source_id="src-1", status="connected", windows=(
            rm.WindowBlock(start=T0, end=T0 + timedelta(days=1), state="examined", events=5),
            rm.WindowBlock(start=T0 + timedelta(days=1), end=T0 + timedelta(days=2), state="incomplete",
                           events_observed=2))),))
    ref = rm.RefBlock(source_id="src-1", raw_locator="row:7")
    finding = rm.FindingBlock(
        finding_id="fnd-1", version=2, job_id="job-1", run_id="run-1", subject_ref="subj-a", period=iv,
        disposition="confirmed", uncertainty="unc-1", review_state="not_requested", created_by="user-a",
        created_at=T0, claims=(rm.ClaimBlock(text=f"subj-a {EVIL}", kind="observed", verification="unchecked",
                                             refs=(ref,)),),
        contrary=(rm.ClaimBlock(text="alt-1", kind="hypothesis", verification="unchecked"),),
        missing_evidence=("miss-1",),
        evidence=(rm.EvidenceItem(ref=ref, state="preserved", evidence_id="ret-1", sha256="s" * 64, intact=True,
                                  excerpt={"resource": "res-zq", "subject_ref": "subj-a"}),),
        mappings=(rm.MappingBlock(framework="attack", technique_id="T0001", catalog_version="v1",
                                  analyst_decision="accepted", contrary_facts=("fact-1",)),))
    base = {"scope": rm.ReportScope(kind="case", case_id="case-1"), "generated_at": T0, "generated_by": "user-a",
            "case": rm.CaseBlock(case_id="case-1", title=EVIL, owner="user-a", outcome="open", created_at=T0),
            "runs": (run,), "findings": (finding,), "recommendations": EVIL, **over}
    # Totals derive from the components; build with them computed, then validate the whole model.
    return rm.ReportModel.model_validate(rm.with_totals(rm.ReportModel.model_construct(**base)).model_dump())


def build() -> rm.ReportModel:
    return model()


def test_totals_are_recomputed_and_unknown_stays_unknown():
    t = build().totals
    assert (t.findings, t.claims, t.event_refs, t.evidence_preserved, t.contrary_items, t.mappings_accepted) == (
        1, 1, 1, 1, 3, 1)
    assert t.per_source[0].events_examined == 5 and t.per_source[0].events_observed_incomplete == 2
    assert t.windows_gap == 1 and t.events_examined == 5
    run = build().runs[0]
    unknown = run.coverage[0].model_copy(update={"windows": (rm.WindowBlock(start=T0, end=T0, state="examined"),)})
    m = rm.with_totals(build().model_copy(update={"runs": (run.model_copy(update={"coverage": (unknown,)}),)}))
    assert m.totals.events_examined is None and m.totals.per_source[0].events_examined is None


def test_a_totals_mismatch_is_refused_by_every_renderer():
    m = build()
    bad = m.model_copy(update={"totals": m.totals.model_copy(update={"findings": 9, "claims": 0})})
    with pytest.raises(rm.TotalsMismatch) as e:
        rm.verified_totals(bad)
    assert e.value.fields == ("findings", "claims")
    for fn in (render_md, render_html, render_csv):
        with pytest.raises(rm.TotalsMismatch):
            fn(bad)
    assert render(m, "md") == render(m, "md")  # deterministic: a stored hash can be checked again


def test_markdown_escapes_markup_links_and_line_starts():
    assert md_escape("](javascript:x)") == r"\]\(javascript\:x\)"
    assert md_escape("<script>") == "&lt;script&gt;"
    assert md_escape("a\n# b\r\n- c") == "a  \n\\# b  \n\\- c"
    assert md_escape("http://x.invalid") == r"http\://x\.invalid"  # no autolink
    out = render_md(build())
    assert "<script>" not in out and "](javascript" not in out and "http://" not in out


def test_html_is_escaped_self_contained_and_locked_down():
    out = render_html(build())
    assert "<script" not in out.lower() and "&lt;script&gt;" in out
    assert "<a " not in out and "<link" not in out and "<img" not in out and "url(" not in out
    assert f'content="{META_CSP}"' in out and "default-src 'none'" in CSP and "script-src 'none'" in CSP
    # frame-ancestors is honoured only as an HTTP header (downloads); in a <meta> browsers ignore it and log an error
    # (browser e2e finding), so the embedded policy is the header policy without it.
    assert "frame-ancestors" in CSP and "frame-ancestors" not in META_CSP and META_CSP in CSP


@pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1", "  =1", '=HYPERLINK("x")'])
def test_csv_cells_never_start_a_formula(value):
    assert csv_cell(value).startswith("'")


def test_csv_quotes_every_cell_and_doubles_quotes():
    out = render_csv(build())
    rows = list(csv.reader(io.StringIO(out)))
    assert all(len(r) == 4 for r in rows)
    assert ["claim", "fnd-1@2#0", "observed/unchecked", f"subj-a {EVIL}"] in rows  # quotes survive the round trip
    assert '""http://x.invalid""' in out and out.splitlines()[0] == '"section","item","field","value"'
    assert not [c for r in rows for c in r if c.startswith(("=", "+", "-", "@"))]


def test_redaction_is_applied_to_the_model_before_rendering():
    users = {"uid-1": "user-a"}
    red = rm.redact(build(), rm.Redaction.named("external"), users)
    blob = red.model_dump_json()
    for v in ("subj-a", "row:7", "res-zq", "user-a", "uid-1"):
        assert v not in blob, v
    assert red.findings[0].subject_ref == "[subject 1]" and red.findings[0].evidence[0].excerpt is None
    assert red.findings[0].evidence[0].ref.raw_locator is None and red.runs[0].actor == "[user 1]"
    assert red.recommendations == EVIL  # recommendations are kept unless excluded
    for fmt in ("md", "html", "csv"):
        out = render(red, fmt).decode()
        assert not [v for v in ("subj-a", "row:7", "res-zq", "user-a", md_escape("subj-a"), md_escape("row:7"),
                                md_escape("user-a"), md_escape("res-zq")) if v in out], fmt
    none = rm.redact(build(), rm.Redaction.of(None, ("recommendations",)), users)
    assert none.recommendations is None and none.redaction.profile == "custom"
    assert "subj-a" in none.model_dump_json()
