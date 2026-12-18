"""Explicit import configuration: bounds, file format and approved field mappings. No production defaults."""

import codecs
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, PositiveInt, model_validator

from argus.contracts import Contract, Precision


class MappingNotApproved(PermissionError):
    """Import was attempted with a mapping that has no recorded approval."""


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


# NormalizedEvent fields a mapping may fill besides timestamp and subject_ref.
TARGETS = frozenset(
    {
        "source_event_id",
        "tenant",
        "device_ref",
        "action",
        "resource",
        "outcome",
        "process.name",
        "process.pid",
        "process.parent_name",
        "process.parent_pid",
        "process.command_line",
    }
)


class FieldMapping(Contract):
    """Versioned source-column -> NormalizedEvent mapping. Import refuses it until approved."""

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None  # approver reference, not a name
    timestamp_field: str
    subject_field: str
    fields: dict[str, str] = Field(default_factory=dict)  # target (see TARGETS) -> source column
    timestamp_formats: tuple[str, ...] = Field(min_length=1)  # "iso8601" or strptime patterns, tried in order
    timezone: str | None = None  # IANA zone applied to naive timestamps
    timestamps_carry_offset: bool = False  # declare instead of timezone: naive values are then rejected
    precision: Precision
    required: tuple[str, ...] = ()  # source columns that must be non-empty (timestamp and subject always are)

    @model_validator(mode="after")
    def _check(self) -> "FieldMapping":
        if self.approved and not self.approved_by:
            raise ValueError("an approved mapping must reference its approver")
        if (self.timezone is None) == (not self.timestamps_carry_offset):
            raise ValueError("declare exactly one of timezone or timestamps_carry_offset")
        if self.timezone is not None:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise ValueError("unknown IANA timezone") from e
        if unknown := set(self.fields) - TARGETS:
            raise ValueError(f"unknown mapping targets: {sorted(unknown)}")
        return self

    @property
    def mapping_version(self) -> str:
        return f"{self.id}:{self.version}"

    @property
    def columns(self) -> set[str]:
        return {self.timestamp_field, self.subject_field, *self.fields.values(), *self.required}
