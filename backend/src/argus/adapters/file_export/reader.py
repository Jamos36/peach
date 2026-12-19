"""Bounded row reader for CSV, JSON array and JSONL, plus the transient field preview.

Rows are yielded as plain dicts of inert values (str/int/float/bool/None, or nested JSON kept as data).
Nothing read here is executed, rendered or logged.
"""

import csv
import json
import os
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import IO, Literal

from pydantic import Field

from argus.contracts import Contract

from .config import FileFormat, ImportBounds
from .staging import FileRejected, StagedFile, open_regular

Values = dict[str, object]
Row = tuple[int, Values | None, str | None]  # (row number from 1, values, reject reason)


def _records(fh: IO[bytes], limit: int, quote: bytes | None) -> Iterator[bytes | None]:
    """Split into logical records (a quoted CSV field may span lines). Over-limit records are drained and
    yielded as None; memory stays within `limit`. Blank records are skipped."""
    while True:
        buf: list[bytes] = []
        size, in_quote = 0, False
        while chunk := fh.readline(limit + 1):
            if quote is not None and chunk.count(quote) % 2:  # doubled quotes keep parity
                in_quote = not in_quote
            size += len(chunk)
            if size <= limit:
                buf.append(chunk)
            if chunk.endswith(b"\n") and not in_quote:
                break
        if size == 0:
            return
        if size > limit:
            yield None
        elif (record := b"".join(buf)).strip():
            yield record


class RowReader:
    """Iterate rows with bounds applied. After iteration, `truncated` says whether rows remained past
    `max_rows`. Whole-file problems raise FileRejected."""

    def __init__(
        self,
        path: Path,
        fmt: FileFormat,
        bounds: ImportBounds,
        columns: Iterable[str] = (),
        max_rows: int | None = None,
        root: Path | None = None,
    ):
        """`root`: the file must lie inside it when opened (in-place reads of the designated export)."""
        self.path, self.fmt, self.bounds, self.root = path, fmt, bounds, root
        self.columns = set(columns)  # CSV header must contain these
        self.max_rows = bounds.max_rows if max_rows is None else min(max_rows, bounds.max_rows)
        self.header: tuple[str, ...] = ()
        self.truncated = False

    def __iter__(self) -> Iterator[Row]:
        n = 0
        fd = open_regular(self.path, self.root)  # once, no symlink, regular file (FileRejected otherwise)
        try:
            with os.fdopen(fd, "rb") as fh:
                items = self._json_array(fh) if self.fmt.kind == "json" else self._lines(fh)
                for values, reason in items:
                    if n == self.max_rows:
                        self.truncated = True
                        return
                    n += 1
                    yield n, values, reason
        except OSError as e:
            raise FileRejected("read_failed") from e

    def _object(self, obj: object) -> tuple[Values | None, str | None]:
        if not isinstance(obj, dict):
            return None, "not_object"
        if len(obj) > self.bounds.max_fields:
            return None, "too_many_fields"
        if any(isinstance(v, str) and len(v) > self.bounds.max_field_chars for v in obj.values()):
            return None, "oversize_field"
        return obj, None

    def _json_array(self, fh: IO[bytes]) -> Iterator[tuple[Values | None, str | None]]:
        # shortcut: whole-document load, bounded by max_file_bytes; use a streaming parser if limits grow.
        data = fh.read(self.bounds.max_file_bytes + 1)
        if len(data) > self.bounds.max_file_bytes:
            raise FileRejected("file_too_large")
        try:
            doc = json.loads(data.decode(self.fmt.encoding))
        except UnicodeDecodeError as e:
            raise FileRejected("invalid_encoding") from e
        except (ValueError, RecursionError) as e:
            raise FileRejected("invalid_json_document") from e
        if not isinstance(doc, list):
            raise FileRejected("not_array")
        for obj in doc:
            yield self._object(obj)

    def _lines(self, fh: IO[bytes]) -> Iterator[tuple[Values | None, str | None]]:
        is_csv = self.fmt.kind == "csv"
        records = _records(fh, self.bounds.max_record_bytes, self.fmt.quotechar.encode() if is_csv else None)
        if is_csv:
            self.header = self._read_header(records)
        for raw in records:
            if raw is None:
                yield None, "oversize_record"
                continue
            try:
                text = raw.decode(self.fmt.encoding)
            except UnicodeDecodeError:
                yield None, "invalid_encoding"
                continue
            yield self._csv_row(text) if is_csv else self._jsonl_row(text)

    def _parse_csv(self, text: str) -> list[str]:
        return next(
            csv.reader([text], delimiter=self.fmt.delimiter, quotechar=self.fmt.quotechar, strict=True)
        )

    def _read_header(self, records: Iterator[bytes | None]) -> tuple[str, ...]:
        raw = next(records, b"")
        if not raw:
            raise FileRejected("missing_header" if raw == b"" else "header_invalid")
        try:
            header = tuple(self._parse_csv(raw.decode(self.fmt.encoding)))
        except (UnicodeDecodeError, csv.Error) as e:
            raise FileRejected("header_invalid") from e
        if len(header) > self.bounds.max_fields:
            raise FileRejected("too_many_fields")
        if "" in header or len(set(header)) != len(header):
            raise FileRejected("header_invalid")
        if not self.columns <= set(header):
            raise FileRejected("mapping_column_missing")
        return header

    def _csv_row(self, text: str) -> tuple[Values | None, str | None]:
        try:
            fields = self._parse_csv(text)
        except csv.Error:
            return None, "csv_parse_error"
        if len(fields) > self.bounds.max_fields:
            return None, "too_many_fields"
        if len(fields) != len(self.header):
            return None, "column_count"
        if any(len(f) > self.bounds.max_field_chars for f in fields):
            return None, "oversize_field"
        return {h: (v if v != "" else None) for h, v in zip(self.header, fields, strict=True)}, None

    def _jsonl_row(self, text: str) -> tuple[Values | None, str | None]:
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return None, "invalid_json"
        return self._object(obj)


# --- field preview --------------------------------------------------------------------------------

Kind = Literal["empty", "boolean", "integer", "number", "timestamp", "string", "nested"]


def _kind(v: object) -> Kind:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if not isinstance(v, str):
        return "nested"
    for kind, parse in (("integer", int), ("number", float), ("timestamp", datetime.fromisoformat)):
        try:
            parse(v)
            return kind
        except ValueError:
            pass
    return "string"


class FieldSummary(Contract):
    name: str
    kinds: tuple[Kind, ...]  # simple types observed in the sample, sorted
    examples: tuple[str, ...]  # distinct values, each cut to max_value_chars
    examples_truncated: bool
    empty: int = Field(ge=0)


class FieldPreview(Contract):
    """TRANSIENT. Contains record values: return only to the authorized caller, never store, log or cache."""

    transient: Literal[True] = True
    file_sha256: str
    rows_sampled: int = Field(ge=0)
    rows_rejected_in_sample: int = Field(ge=0)
    fields: tuple[FieldSummary, ...]


def preview_fields(
    staged: StagedFile,
    fmt: FileFormat,
    bounds: ImportBounds,
    *,
    sample_rows: int,
    examples: int,
    max_value_chars: int,
) -> FieldPreview:
    reader = RowReader(staged.path, fmt, bounds, max_rows=sample_rows, root=staged.root)
    names: dict[str, None] = {}  # first appearance order (CSV: header order)
    kinds: dict[str, set[str]] = {}
    seen: dict[str, dict[str, None]] = {}  # distinct example texts, untruncated
    empty: dict[str, int] = {}
    rows = rejected = 0
    for _, values, _reason in reader:
        rows += 1
        if values is None:
            rejected += 1
            continue
        for name, v in values.items():
            names.setdefault(name)
            if v is None or v == "":
                empty[name] = empty.get(name, 0) + 1
                continue
            kinds.setdefault(name, set()).add(_kind(v))
            ex = seen.setdefault(name, {})
            if len(ex) < examples:
                ex.setdefault(v if isinstance(v, str) else json.dumps(v, sort_keys=True))
    names.update(dict.fromkeys(reader.header))
    return FieldPreview(
        file_sha256=staged.sha256,
        rows_sampled=rows,
        rows_rejected_in_sample=rejected,
        fields=tuple(
            FieldSummary(
                name=name,
                kinds=tuple(sorted(kinds.get(name, ()))),
                empty=empty.get(name, 0),
                examples=tuple(t[:max_value_chars] for t in seen.get(name, {})),
                examples_truncated=any(len(t) > max_value_chars for t in seen.get(name, {})),
            )
            for name in names
        ),
    )
