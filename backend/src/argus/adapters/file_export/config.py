"""Explicit import configuration: bounds, file format and approved field mappings. No production defaults."""

import codecs
from typing import Literal

from pydantic import PositiveInt, model_validator

from argus.contracts import Contract

from ..common import TARGETS, FieldMapping, MappingNotApproved

__all__ = ["TARGETS", "FieldMapping", "FileFormat", "ImportBounds", "MappingNotApproved"]


class ImportBounds(Contract):
    """Every limit is required; real values are site configuration (P-007). Tests construct their own."""

    max_file_bytes: PositiveInt
    max_rows: PositiveInt  # rows read per scan; further rows are reported as truncation
    max_record_bytes: PositiveInt  # one CSV record (incl. quoted newlines) or one JSONL line
    max_field_chars: PositiveInt
    max_fields: PositiveInt
    max_page_size: PositiveInt


class FileFormat(Contract):
    kind: Literal["csv", "json", "jsonl"]
    encoding: str
    delimiter: str | None = None  # CSV only, required there
    quotechar: str | None = None  # CSV only, required there; quotes are escaped by doubling

    @model_validator(mode="after")
    def _explicit(self) -> "FileFormat":
        try:
            codecs.lookup(self.encoding)
        except LookupError as e:
            raise ValueError("unknown encoding") from e
        # Records are split on bytes, so the encoding must keep ASCII structure bytes as-is.
        if '\n,"{}[]'.encode(self.encoding, errors="replace") != b'\n,"{}[]':
            raise ValueError("encoding must be ASCII compatible")
        if self.kind == "csv":
            for ch in (self.delimiter, self.quotechar):
                if ch is None or len(ch) != 1 or not ch.isascii() or ch in "\r\n":
                    raise ValueError("csv needs a single ASCII delimiter and quotechar")
            if self.delimiter == self.quotechar:
                raise ValueError("delimiter and quotechar must differ")
        elif self.delimiter is not None or self.quotechar is not None:
            raise ValueError("delimiter and quotechar apply to csv only")
        return self
