"""17C optional renderers (JSON, PDF, DOCX, XLSX) and scoped briefings from the same approved report model, without
the API: registry availability, deterministic bytes, reconciliation of case ids, dates, counts and redaction across
every enabled format, spreadsheet formula safety and briefing contents. Structural fixtures only (opaque tokens,
adversarial markers)."""

import csv
import html
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from datetime import datetime

import pytest
from test_reports_render import EVIL, T0, model

from argus.reports import formats as rf
from argus.reports import model as rm
from argus.reports.render import render as legacy_render

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


# Parse every format back into plain text or rows ------------------------------------------------------------

def pdf_lines(data: bytes) -> list[str]:
    text = data.decode("latin-1")
    out = []
    for m in re.finditer(r"\(((?:\\.|[^\\)])*)\) Tj", text):
        s = re.sub(r"\\([0-7]{3})", lambda x: chr(int(x.group(1), 8)), m.group(1))
        out.append(re.sub(r"\\(.)", r"\1", s))
    return out


def docx_paragraphs(data: bytes) -> list[str]:
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    return ["".join(t.text or "" if t.tag == W + "t" else "\n" for t in p.iter() if t.tag in (W + "t", W + "br"))
            for p in root.iter(W + "p")]


def xlsx_sheets(data: bytes) -> dict[str, list[list[str]]]:
    z = zipfile.ZipFile(io.BytesIO(data))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    names = [s.get("name") for s in wb.iter(S + "sheet")]
    out = {}
    for i, name in enumerate(names, 1):
        root = ET.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
        out[name] = [["".join(t.text or "" for t in c.iter(S + "t")) for c in row.iter(S + "c")]
                     for row in root.iter(S + "row")]
    return out


def rows_of(fmt: str, data: bytes) -> list[list[str]]:
    """Table formats: the (section, item, field, value) rows after the header."""
    if fmt == "csv":
        return list(csv.reader(io.StringIO(data.decode())))[1:]
    rows = []
    for sheet in xlsx_sheets(data).values():
        rows += sheet[1:]
    return rows


def text_of(fmt: str, data: bytes) -> str:
    """Plain text of a rendering, one line per paragraph or row, for value checks."""
    if fmt == "md":
        return html.unescape(re.sub(r"\\(.)", r"\1", data.decode())).replace("**", "")
    if fmt == "html":
        s = data.decode().replace("</dt><dd>", ": ")
        return html.unescape(re.sub(r"<[^>]+>", "\n", s.split("<body>", 1)[1]))
    if fmt == "pdf":
        # Wrapped lines rejoin with a space; values are tested as whitespace-free tokens or whole short lines.
        return "\n".join(pdf_lines(data))
    if fmt == "docx":
        return "\n".join(docx_paragraphs(data))
    if fmt in ("csv", "xlsx"):
        return "\n".join("\t".join(r) for r in rows_of(fmt, data))
    return data.decode()


def raw_texts(fmt: str, data: bytes) -> list[str]:
    """Every byte of the rendering as text: zip members decoded too (stored, so nothing is hidden by compression)."""
    if fmt in ("docx", "xlsx"):
        z = zipfile.ZipFile(io.BytesIO(data))
        return [z.read(n).decode() for n in z.namelist()]
    return [data.decode("latin-1" if fmt == "pdf" else "utf-8")]


ALL = ("md", "html", "csv", "json", "pdf", "docx", "xlsx")
DOCS = ("md", "html", "pdf", "docx")


@pytest.fixture(autouse=True)
def _fresh_probes():
    rf.probe_cache_clear()
    yield
    rf.probe_cache_clear()


# Registry ----------------------------------------------------------------------------------------------------

def test_every_stdlib_renderer_is_available_and_the_legacy_bytes_are_unchanged():
    assert rf.FORMATS == ALL and rf.available() == ALL
    m = model()
    for fmt in ("md", "html", "csv"):  # signed 17B versions keep verifying: the same bytes as before
        for draft in (False, True):
            assert rf.render(m, fmt, draft=draft) == legacy_render(m, fmt, draft=draft)
    info = {i.format: i for i in rf.describe()}
    assert info["pdf"].available and info["pdf"].content_type == "application/pdf" and not info["pdf"].previewable
    assert info["json"].previewable and info["xlsx"].extension == "xlsx"


def test_an_unavailable_renderer_is_hidden_everywhere(monkeypatch):
    monkeypatch.setitem(rf.RENDERERS, "pdf", replace(rf.RENDERERS["pdf"], probe=lambda: "font_missing"))
    rf.probe_cache_clear()
    assert "pdf" not in rf.available()
    pdf = next(i for i in rf.describe() if i.format == "pdf")
    assert (pdf.available, pdf.reason) == (False, "font_missing")
    with pytest.raises(rf.RendererUnavailable):
        rf.render(model(), "pdf")
    keys = set(rf.signed_hashes(model()))
    assert "pdf" not in keys and "briefing:pdf" not in keys and {"md", "briefing:md", "xlsx"} <= keys

    def broken():
        raise OSError("probe-zq")

    monkeypatch.setitem(rf.RENDERERS, "docx", replace(rf.RENDERERS["docx"], probe=broken))
    rf.probe_cache_clear()
    assert "docx" not in rf.available()  # a failing probe hides the format; it never breaks the others


def test_every_format_is_deterministic_and_keys_round_trip():
    m = model()
    hashes = rf.signed_hashes(m)
    assert set(hashes) == {*ALL, *(f"briefing:{f}" for f in ALL)}
    for key, sha in hashes.items():
        fmt, briefing = rf.parse_key(key)
        assert rf.key(fmt, briefing) == key
        assert rm.sha256(rf.render(m, fmt, briefing=briefing)) == sha, key
    for fmt in ("docx", "xlsx"):
        z = zipfile.ZipFile(io.BytesIO(rf.render(m, fmt)))
        assert z.testzip() is None
        assert {(i.date_time, i.compress_type) for i in z.infolist()} == {((1980, 1, 1, 0, 0, 0), zipfile.ZIP_STORED)}


def test_a_totals_mismatch_is_refused_by_every_format():
    m = model()
    bad = m.model_copy(update={"totals": m.totals.model_copy(update={"findings": 9})})
    for fmt in ALL:
        for briefing in (False, True):
            with pytest.raises(rm.TotalsMismatch):
                rf.render(bad, fmt, briefing=briefing)


# Reconciliation ----------------------------------------------------------------------------------------------

def test_case_ids_dates_and_counts_reconcile_across_every_format():
    m = model()  # the fixture has no period block: add one so dates are checked too
    m = rm.ReportModel.model_validate({**m.model_dump(), "period": {"start": T0, "end": T0.replace(day=3),
                                                                      "basis": "runs"}})
    t = m.totals
    period = "2026-01-01T00:00:00+00:00 to 2026-01-03T00:00:00+00:00"
    expect = [f"Case: {m.case.case_id}", f"Period: {period} (runs)",
              f"Generated: {m.generated_at.isoformat()} by {m.generated_by}", f"Findings: {t.findings}",
              f"Claims: {t.claims}", f"Evidence references: {t.event_refs}",
              f"Contrary and missing items: {t.contrary_items}", f"Coverage gap windows: {t.windows_gap}",
              f"Events examined: {t.events_examined}",
              "Finding fnd-1 version 2"]
    for fmt in DOCS:
        text = text_of(fmt, rf.render(m, fmt))
        assert [x for x in expect if x not in text] == [], fmt

    csv_rows = rows_of("csv", rf.render(m, "csv"))
    assert sorted(rows_of("xlsx", rf.render(m, "xlsx"))) == sorted(csv_rows)  # the same cells, split into sheets
    cells = {(r[0], r[1], r[2]): r[3] for r in csv_rows}
    assert cells[("report", "case-1", "period_start")] == "2026-01-01T00:00:00+00:00"
    assert cells[("report", "case-1", "period_end")] == "2026-01-03T00:00:00+00:00"
    for k, v in t.model_dump(exclude={"per_source", "alerts_by_status"}).items():
        assert cells[("totals", "", k)] == ("unknown" if v is None else str(v)), k

    data = json.loads(rf.render(m, "json"))
    assert data["schema"] == "argus.report/1" and data["draft"] is False
    assert data["report"] == m.model_dump(mode="json")  # the model itself, totals included and verified
    assert data["report"]["case"]["case_id"] == "case-1" and data["report"]["totals"]["findings"] == t.findings

    # The briefing reconciles to the same model.
    b = json.loads(rf.render(m, "json", briefing=True))
    assert b["schema"] == "argus.briefing/1"
    brief = b["briefing"]
    assert (brief["case_id"], brief["period"], brief["summary"]["findings"], brief["generated_at"]) == (
        "case-1", data["report"]["period"], t.findings, data["report"]["generated_at"])
    assert datetime.fromisoformat(brief["period"]["start"]) == T0  # JSON writes times as the model's JSON does
    assert [f["finding_id"] for f in brief["findings"]] == ["fnd-1"]
    for fmt in DOCS:
        text = text_of(fmt, rf.render(m, fmt, briefing=True))
        assert [x for x in ("Case: case-1", f"Period: {period} (runs)", f"Findings: {t.findings}",
                            "Finding fnd-1 version 2") if x not in text] == [], fmt
    b_rows = rows_of("csv", rf.render(m, "csv", briefing=True))
    assert sorted(rows_of("xlsx", rf.render(m, "xlsx", briefing=True))) == sorted(b_rows)
    assert ["summary", "", "findings", "1"] in b_rows and ["briefing", "case-1", "case_id", "case-1"] in b_rows


def test_redacted_values_are_absent_from_every_format_and_briefing():
    users = {"user-a": "name-zq"}
    full = model()
    assert "row:7" in text_of("pdf", rf.render(full, "pdf")) and "res-zq" in text_of("docx", rf.render(full, "docx"))
    red = rm.redact(full, rm.Redaction.named("external"), users)
    excluded = ("subj-a", "row:7", "res-zq", "user-a", "name-zq")
    for fmt in ALL:
        for briefing in (False, True):
            out = rf.render(red, fmt, briefing=briefing)
            texts = [text_of(fmt, out), *raw_texts(fmt, out)]
            assert [(v, i) for v in excluded for i, x in enumerate(texts) if v in x] == [], (fmt, briefing)
            assert "[subject 1]" in texts[0], (fmt, briefing)
    for fmt in DOCS:
        assert "Redaction: external (excluded: subjects, locators" in text_of(fmt, rf.render(red, fmt)), fmt


# Format safety -----------------------------------------------------------------------------------------------

def test_xlsx_cells_are_inert_strings_and_formula_prefixed():
    long = "x" * 40000
    m = model(recommendations="=1+1\x01￾" + long)
    data = rf.render(m, "xlsx")
    z = zipfile.ZipFile(io.BytesIO(data))
    sheets = xlsx_sheets(data)
    assert list(sheets) == ["Summary", "Findings", "Evidence", "Coverage"]
    for name in z.namelist():
        if name.startswith("xl/worksheets/"):
            root = ET.fromstring(z.read(name))  # well-formed despite control and non-characters in the input
            cells = list(root.iter(S + "c"))
            assert cells and {c.get("t") for c in cells} == {"inlineStr"}
            assert not list(root.iter(S + "f")) and not list(root.iter(S + "v"))  # no formula, no typed value
    values = [r[3] for rows in sheets.values() for r in rows[1:]]
    assert EVIL in values and "subj-a " + EVIL in values  # inert text, kept as written
    reco = [r for r in sheets["Summary"] if r[0] == "recommendations"]
    assert reco[0][3].startswith("'=1+1") and all(len(r[3]) <= 32767 for r in reco)
    assert "".join(r[3] for r in reco) == "'=1+1" + long  # split across rows, nothing lost, nothing evaluated
    assert all(not v.lstrip(" ").startswith(("=", "+", "-", "@")) for v in values)


def test_docx_and_pdf_carry_text_only():
    m = model(recommendations="paren ) ( \\ back\nline-2 ☃ café")
    docx = rf.render(m, "docx")
    z = zipfile.ZipFile(io.BytesIO(docx))
    assert sorted(z.namelist()) == ["[Content_Types].xml", "_rels/.rels", "word/document.xml"]
    paras = docx_paragraphs(docx)
    assert "paren ) ( \\ back\nline-2 ☃ café" in paras and EVIL in "\n".join(paras)

    pdf = rf.render(m, "pdf")
    raw = pdf.decode("latin-1")
    assert raw.startswith("%PDF-1.4") and raw.endswith("%%EOF\n")
    for bad in ("/JavaScript", "/JS", "/URI", "/Launch", "/Annots", "/OpenAction", "/AA", "/EmbeddedFile"):
        assert bad not in raw
    lines = pdf_lines(pdf)
    assert "paren ) ( \\ back" in lines and "line-2 [U+2603] café" in lines
    assert all(len(x) <= 90 for x in lines)
    # Every xref offset points at its object.
    at = raw.rindex("\nxref\n") + 1
    xref = raw[at:]
    offsets = [int(x[:10]) for x in re.findall(r"(\d{10} 00000 n)", xref)]
    for i, off in enumerate(offsets, 1):
        assert raw[off:].startswith(f"{i} 0 obj"), i
    assert int(re.search(r"startxref\n(\d+)", raw).group(1)) == at


# Briefings ---------------------------------------------------------------------------------------------------

def test_briefing_is_short_and_states_coverage_limits():
    m = model()
    brief = json.loads(rf.render(m, "json", briefing=True))["briefing"]
    assert brief["scope"] == {"kind": "case", "case_id": "case-1", "job_id": None, "finding_id": None}
    f = brief["findings"][0]
    assert (f["disposition"], f["claims"], f["contrary_items"]) == ("confirmed", [f"subj-a {EVIL}"], 3)
    assert f["evidence"] == {"live": 0, "preserved": 1, "unresolved": 0}
    limits = "\n".join(brief["coverage_limits"])
    assert "coverage label unknown (module_unavailable)" in limits
    assert "src-1: 1 incomplete and 0 not committed windows" in limits
    assert brief["recommendations"] == EVIL
    md = text_of("md", rf.render(m, "md", briefing=True))
    assert md.startswith("# Briefing: ") and "Coverage limits" in md
    full_md = text_of("md", rf.render(m, "md"))
    for detail in ("Plan hash", "res-zq", "excerpt", "T0001"):  # detail stays in the full report
        assert detail in full_md and detail not in md, detail
    draft = text_of("md", rf.render(m, "md", draft=True, briefing=True))
    assert "DRAFT: not signed off" in draft
    excluded = rm.redact(m, rm.Redaction.of(None, ("recommendations",)), {})
    assert json.loads(rf.render(excluded, "json", briefing=True))["briefing"]["recommendations"] is None
    assert "Excluded by the redaction profile." in text_of("md", rf.render(excluded, "md", briefing=True))
