"""A minimal text-only PDF writer (17C), standard library only.

PDF 1.4, A4 pages, the built-in Courier and Courier-Bold fonts (no embedded font, so the fixed width makes line
wrapping exact), WinAnsi encoding. Deterministic: no dates, ids or producer metadata; uncompressed content streams.
Inert: no annotations, links, actions, scripts, forms, attachments or images; text goes in as escaped string
literals only.

Characters: printable ASCII and Latin-1 are written as they are; any other character is written as its code point,
`[U+XXXX]`, so nothing is silently lost (shortcut: no Unicode font; upgrade when a dependency-approved PDF library
with font embedding is available). Control characters other than line breaks are dropped.
"""

import re
import textwrap
from collections.abc import Iterable

from .render import Row

WIDTH = 90  # characters per line: 9 pt Courier (5.4 pt per character) on A4 with 48 pt margins
_PAGE_W, _PAGE_H, _MARGIN, _SIZE, _LEADING = 595, 842, 48, 9, 11
_TOP = _PAGE_H - _MARGIN
_LINES = (_TOP - _MARGIN) // _LEADING + 1
_NEWLINES = re.compile(r"\r\n|\r|\n| | ")


def _latin(text: str) -> str:
    out = []
    for ch in text:
        o = ord(ch)
        if ch == "\t":
            out.append(" ")
        elif 0x20 <= o <= 0x7E or 0xA0 <= o <= 0xFF:
            out.append(ch)
        elif o > 0xFF:
            out.append(f"[U+{o:04X}]")
    return "".join(out)


def _literal(text: str) -> str:
    out = []
    for ch in text:
        if ch in "\\()":
            out.append("\\" + ch)
        elif ord(ch) > 0x7E:
            out.append(f"\\{ord(ch):03o}")
        else:
            out.append(ch)
    return "(" + "".join(out) + ")"


def _wrap(text: str, first: str = "", rest: str = "") -> list[str]:
    lines = []
    for i, part in enumerate(_NEWLINES.split(text)):
        lines += textwrap.wrap(_latin(part), WIDTH, initial_indent=first if i == 0 else rest, subsequent_indent=rest,
                               break_on_hyphens=False, drop_whitespace=True) or [first if i == 0 else ""]
    return lines


def _lines(rows: Iterable[Row]) -> list[tuple[str, str]]:
    """(font, text) lines: F2 bold for headings."""
    out: list[tuple[str, str]] = []
    for row in rows:
        if row[0] == "h":
            if out:
                out.append(("F1", ""))
            out += [("F2", x) for x in _wrap(row[2])]
        elif row[0] == "kv":
            out += [("F1", x) for x in _wrap(f"{row[1]}: {row[2]}", rest="    ")]
        elif row[0] == "li":
            out += [("F1", x) for x in _wrap(row[1], first="- ", rest="  ")]
        else:
            out.append(("F1", ""))
            out += [("F1", x) for x in _wrap(row[1])]
    return out


def pdf(rows: Iterable[Row]) -> bytes:
    lines = _lines(rows)
    pages = [lines[i:i + _LINES] for i in range(0, len(lines), _LINES)] or [[]]
    objects = ["<< /Type /Catalog /Pages 2 0 R >>",
               "<< /Type /Pages /Kids [" + " ".join(f"{5 + 2 * i} 0 R" for i in range(len(pages)))
               + f"] /Count {len(pages)} >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold /Encoding /WinAnsiEncoding >>"]
    for n, page in enumerate(pages, 1):
        ops = [f"BT\n/F1 {_SIZE} Tf\n{_LEADING} TL\n{_MARGIN} {_TOP} Td"]
        font = "F1"
        for f, text in page:
            if f != font:
                ops.append(f"/{f} {_SIZE} Tf")
                font = f
            ops.append(f"{_literal(text)} Tj\nT*")
        ops.append(f"ET\nBT\n/F1 8 Tf\n{_MARGIN} 24 Td\n{_literal(f'page {n} of {len(pages)}')} Tj\nET")
        stream = "\n".join(ops) + "\n"
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W} {_PAGE_H}] /Resources << /Font "
                       f"<< /F1 3 0 R /F2 4 0 R >> >> /Contents {6 + 2 * (n - 1)} 0 R >>")
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}endstream")
    out = "%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("ascii")  # every non-ASCII byte is an octal escape inside a string literal
