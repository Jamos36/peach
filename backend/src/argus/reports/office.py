"""DOCX and XLSX writers (17C) with the standard library only: minimal Office Open XML packages.

- Deterministic: entries in a fixed order, every entry stored (no compression, so the bytes do not depend on the
  zlib build) with a fixed 1980-01-01 timestamp and fixed attributes; no document properties, ids or dates.
- Inert: text only. No macros, external relationships, hyperlinks, fields or images. Characters XML 1.0 cannot carry
  are dropped; everything else is escaped.
- XLSX: every cell is an inline string (never a formula or a typed value) and goes through the same formula guard
  as the CSV (`csv_cell`), so the cells equal the CSV cells; a value longer than a cell holds continues on the next
  row with the same section, item and field. Sheets: Summary, Findings, Evidence, Coverage.
- DOCX: one paragraph per outline row; headings bold and larger, label-value rows with a bold label, list rows
  indented; line breaks inside a value kept as breaks.
"""

import io
import re
import zipfile
from collections.abc import Iterable
from typing import Any
from xml.sax.saxutils import escape

from .render import TABLE_HEADER, Row, csv_cell

_NOT_XML = re.compile("[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]")
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CELL_MAX = 32767  # characters an XLSX cell holds


def _x(text: str) -> str:
    return escape(_NOT_XML.sub("", text))


def _zip(parts: Iterable[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in parts:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 0
            info.external_attr = 0
            z.writestr(info, text.encode("utf-8"))
    return buf.getvalue()


def _types(overrides: Iterable[tuple[str, str]]) -> str:
    return (_XML + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(f'<Override PartName="{p}" ContentType="{t}"/>' for p, t in overrides) + "</Types>")


def _rels(targets: Iterable[tuple[str, str]]) -> str:
    return (_XML + f'<Relationships xmlns="{_PKG_REL}">'
            + "".join(f'<Relationship Id="rId{i}" Type="{_DOC_REL}/{kind}" Target="{target}"/>'
                      for i, (kind, target) in enumerate(targets, 1)) + "</Relationships>")


# DOCX --------------------------------------------------------------------------------------------------------

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SIZES = {1: 36, 2: 30, 3: 26, 4: 22}  # half-points


def _run(text: str, props: str = "") -> str:
    lines = _NOT_XML.sub("", text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    body = "<w:br/>".join(f'<w:t xml:space="preserve">{escape(x)}</w:t>' for x in lines)
    return f"<w:r>{f'<w:rPr>{props}</w:rPr>' if props else ''}{body}</w:r>"


def docx(rows: Iterable[Row]) -> bytes:
    paras = []
    for row in rows:
        if row[0] == "h":
            props = f'<w:b/><w:sz w:val="{_SIZES.get(row[1], 22)}"/>'
            paras.append(f'<w:p><w:pPr><w:spacing w:before="240" w:after="80"/></w:pPr>{_run(row[2], props)}</w:p>')
        elif row[0] == "kv":
            paras.append(f"<w:p>{_run(row[1] + ': ', '<w:b/>')}{_run(row[2])}</w:p>")
        elif row[0] == "li":
            paras.append(f'<w:p><w:pPr><w:ind w:left="360" w:hanging="200"/></w:pPr>{_run("- " + row[1])}</w:p>')
        else:
            paras.append(f"<w:p>{_run(row[1])}</w:p>")
    document = (_XML + f'<w:document xmlns:w="{_W}"><w:body>' + "".join(paras)
                + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" '
                  'w:bottom="1134" w:left="1134" w:header="0" w:footer="0" w:gutter="0"/></w:sectPr>'
                  "</w:body></w:document>")
    main = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    return _zip((("[Content_Types].xml", _types((("/word/document.xml", main),))),
                 ("_rels/.rels", _rels((("officeDocument", "word/document.xml"),))),
                 ("word/document.xml", document)))


# XLSX --------------------------------------------------------------------------------------------------------

_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SHEETS = ("Summary", "Findings", "Evidence", "Coverage")
_SHEET_OF = {
    **dict.fromkeys(("finding", "claim", "claim_ref", "contrary", "missing_evidence", "removed_claim", "mapping",
                     "mapping_contrary", "challenge", "alert", "note"), "Findings"),
    **dict.fromkeys(("evidence", "evidence_preserved", "evidence_reason", "excerpt"), "Evidence"),
    **dict.fromkeys(("run", "selection", "selection_exclusion", "coverage_policy", "source_status", "window",
                     "coverage_limit"), "Coverage"),
}  # anything else (report, briefing, totals, summary, recommendations, sign-off, draft) goes to Summary
_STYLES = (_XML + f'<styleSheet xmlns="{_S}"><fonts count="1"><font><sz val="11"/><name val="Calibri"/></font>'
           '</fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill '
           'patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/>'
           '<diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" '
           'borderId="0"/></cellStyleXfs><cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" '
           'xfId="0"/></cellXfs></styleSheet>')


def _sheet(rows: list[tuple[str, ...]]) -> str:
    out = []
    for r, row in enumerate(rows, 1):
        cells = "".join(f'<c r="{"ABCD"[i]}{r}" t="inlineStr"><is><t xml:space="preserve">{_x(v)}</t></is></c>'
                        for i, v in enumerate(row))
        out.append(f'<row r="{r}">{cells}</row>')
    return _XML + f'<worksheet xmlns="{_S}"><sheetData>' + "".join(out) + "</sheetData></worksheet>"


def xlsx(rows: Iterable[tuple[str, str, str, Any]]) -> bytes:
    sheets: dict[str, list[tuple[str, ...]]] = {s: [TABLE_HEADER] for s in SHEETS}
    for row in rows:
        cells = tuple(_NOT_XML.sub("", csv_cell(c)) for c in row)
        value = cells[3]
        for i in range(0, max(len(value), 1), CELL_MAX):
            sheets[_SHEET_OF.get(row[0], "Summary")].append((*cells[:3], value[i:i + CELL_MAX]))
    workbook = (_XML + f'<workbook xmlns="{_S}" xmlns:r="{_DOC_REL}"><sheets>'
                + "".join(f'<sheet name="{s}" sheetId="{i}" r:id="rId{i}"/>' for i, s in enumerate(SHEETS, 1))
                + "</sheets></workbook>")
    sheet_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
    overrides = [("/xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"),
                 *((f"/xl/worksheets/sheet{i}.xml", sheet_type) for i in range(1, len(SHEETS) + 1)),
                 ("/xl/styles.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml")]
    return _zip((("[Content_Types].xml", _types(overrides)),
                 ("_rels/.rels", _rels((("officeDocument", "xl/workbook.xml"),))),
                 ("xl/workbook.xml", workbook),
                 ("xl/_rels/workbook.xml.rels", _rels((*(("worksheet", f"worksheets/sheet{i}.xml")
                                                         for i in range(1, len(SHEETS) + 1)),
                                                       ("styles", "styles.xml")))),
                 *((f"xl/worksheets/sheet{i}.xml", _sheet(sheets[s])) for i, s in enumerate(SHEETS, 1)),
                 ("xl/styles.xml", _STYLES)))
