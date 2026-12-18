"""Report renderer registry (17C): every format renders the same approved, already redacted report model.

Markdown, HTML, CSV (17B) and JSON are always available. PDF, DOCX and XLSX are optional renderers written with the
standard library (argus.reports.pdf, argus.reports.office); each has an availability probe, a self-test rendering
run once per process. A format whose probe fails is hidden: it is not listed as available, cannot be rendered or
exported, and is left out of the hashes a sign-off records.

Each format renders either the full report or its briefing (argus.reports.briefing) from the same model and totals.
Signed versions record one hash per enabled rendering, keyed `<format>` and `briefing:<format>`; the same key is the
format an export records.

JSON: the model itself (totals included, verified) or the briefing data, under a schema version; sorted keys,
two-space indent, UTF-8, so the bytes are deterministic.
"""

import json
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from io import BytesIO
from typing import Any, Literal

from argus.contracts import Contract

from . import briefing as br
from .model import ReportModel, sha256, verified_totals
from .office import docx, xlsx
from .pdf import pdf
from .render import DRAFT_BANNER, csv_table, doc_rows, html_outline, md_outline, table_rows

Format = Literal["md", "html", "csv", "json", "pdf", "docx", "xlsx"]
FORMATS: tuple[Format, ...] = ("md", "html", "csv", "json", "pdf", "docx", "xlsx")
REPORT_SCHEMA = "argus.report/1"
BRIEFING_SCHEMA = "argus.briefing/1"


class RendererUnavailable(LookupError):
    def __init__(self, fmt: str, reason: str | None):
        super().__init__(f"the {fmt} renderer is unavailable: {reason}")
        self.format, self.reason = fmt, reason


@dataclass(frozen=True)
class Document:
    """What a writer reads: one rendering (report or briefing) of one model."""

    title: str
    outline: tuple  # rows for document formats
    table: tuple  # (section, item, field, value) rows for table formats
    data: dict[str, Any]  # JSON body
    draft: bool


def document(m: ReportModel, draft: bool = False, briefing: bool = False) -> Document:
    t = verified_totals(m)
    if briefing:
        b = br.data(m, t)
        return Document(f"Briefing: {m.case.title}", tuple(br.outline(m, b, draft)), tuple(br.table(m, b, draft)),
                        {"schema": BRIEFING_SCHEMA, "briefing": b}, draft)
    return Document(f"Investigation report: {m.case.title}", tuple(doc_rows(m, t, draft)),
                    tuple(table_rows(m, t, draft)), {"schema": REPORT_SCHEMA, "report": m.model_dump(mode="json")},
                    draft)


def _json(d: Document) -> bytes:
    body = {**d.data, "draft": d.draft, **({"notice": DRAFT_BANNER} if d.draft else {})}
    return (json.dumps(body, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


@dataclass(frozen=True)
class Renderer:
    label: str
    extension: str
    content_type: str
    previewable: bool  # text the draft preview can show inertly
    write: Callable[[Document], bytes]
    probe: Callable[[], str | None] = lambda: None  # None: available; else the reason it is not


_SAMPLE = Document("probe", (("h", 1, "probe"), ("kv", "k", "v"), ("li", "x"), ("p", "y")),
                   (("probe", "", "k", "v"),), {}, False)


def _probe_pdf() -> str | None:
    data = pdf(_SAMPLE.outline)
    return None if data.startswith(b"%PDF-1.4") and data.endswith(b"%%EOF\n") else "self_test_failed"


def _probe_zip(write: Callable[[Document], bytes]) -> Callable[[], str | None]:
    def probe() -> str | None:
        with zipfile.ZipFile(BytesIO(write(_SAMPLE))) as z:
            return None if z.testzip() is None else "self_test_failed"
    return probe


def _docx(d: Document) -> bytes:
    return docx(d.outline)


def _xlsx(d: Document) -> bytes:
    return xlsx(d.table)


RENDERERS: dict[str, Renderer] = {
    "md": Renderer("Markdown", "md", "text/markdown; charset=utf-8", True, lambda d: md_outline(d.outline).encode()),
    "html": Renderer("HTML", "html", "text/html; charset=utf-8", True,
                     lambda d: html_outline(d.outline, d.title).encode()),
    "csv": Renderer("CSV", "csv", "text/csv; charset=utf-8", True, lambda d: csv_table(d.table).encode()),
    "json": Renderer("JSON", "json", "application/json", True, _json),
    "pdf": Renderer("PDF", "pdf", "application/pdf", False, lambda d: pdf(d.outline), _probe_pdf),
    "docx": Renderer("Word (DOCX)", "docx",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document", False, _docx,
                     _probe_zip(_docx)),
    "xlsx": Renderer("Excel (XLSX)", "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     False, _xlsx, _probe_zip(_xlsx)),
}


@cache
def _probe(r: Renderer) -> str | None:
    try:
        return r.probe()
    except Exception as e:  # noqa: BLE001 - a broken optional renderer hides its format, never breaks the rest
        return f"probe_failed: {type(e).__name__}"


def probe_cache_clear() -> None:
    _probe.cache_clear()


def reason(fmt: str) -> str | None:
    """None when the format can be rendered, else why not."""
    r = RENDERERS.get(fmt)
    return "unknown_format" if r is None else _probe(r)


def available() -> tuple[str, ...]:
    return tuple(f for f in FORMATS if reason(f) is None)


class FormatInfo(Contract):
    format: Format
    label: str
    extension: str
    content_type: str
    previewable: bool
    available: bool
    reason: str | None = None


def describe() -> list[FormatInfo]:
    return [FormatInfo(format=f, label=r.label, extension=r.extension, content_type=r.content_type,
                       previewable=r.previewable, available=(why := reason(f)) is None, reason=why)
            for f, r in ((f, RENDERERS[f]) for f in FORMATS)]


def render(m: ReportModel, fmt: str, draft: bool = False, briefing: bool = False) -> bytes:
    if (why := reason(fmt)) is not None:
        raise RendererUnavailable(fmt, why)
    return RENDERERS[fmt].write(document(m, draft, briefing))


def key(fmt: str, briefing: bool) -> str:
    return f"briefing:{fmt}" if briefing else fmt


def parse_key(value: str) -> tuple[str, bool]:
    kind, _, fmt = value.rpartition(":")
    return fmt, kind == "briefing"


def signed_hashes(m: ReportModel) -> dict[str, str]:
    """SHA-256 of every enabled rendering (report and briefing) of a signed model."""
    return {key(f, b): sha256(render(m, f, briefing=b)) for f in available() for b in (False, True)}
