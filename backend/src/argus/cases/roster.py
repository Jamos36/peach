"""Authoritative tenure and eligibility roster (05B) for random samples and tenure checks.

The operator supplies a roster export (CSV) inside `settings.import_dir` and an approved definition at
`<config_dir>/rosters/<id>.json`:

    {"id": "roster-1", "version": "1", "approved": true, "approved_by": "<approval ref>",
     "authority": "<reference to the authoritative system export>", "path": "/abs/path/in/import_dir/roster.csv",
     "subject_field": "...", "tenure_start_field": "...", "tenure_end_field": "...",
     "attributes": {"<filter name>": "<column>"}, "date_format": "%Y-%m-%d",
     "max_bytes": <int>, "max_rows": <int>}

Bounds have no defaults (P-007). A roster over its bounds is refused whole, never truncated (a sample from a
truncated roster would be biased). Tenure: `tenure_start` is the first day, `tenure_end` the last day (inclusive);
an empty end means ongoing. A missing or unparseable start, or an unparseable end, is unknown tenure. Rows are
read in memory for the request only; nothing from the roster is stored except ids a selection names.
"""

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field, PositiveInt

from argus.contracts import Contract
from argus.settings import Settings

SUBJECT_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$")


class RosterUnavailable(Exception):
    """The roster cannot be used. `code` is a stable machine code; no content is carried."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class RosterDefinition(Contract):
    id: str = Field(pattern=_NAME.pattern)
    version: str = Field(min_length=1, max_length=64)
    approved: bool
    approved_by: str | None = None
    authority: str = Field(min_length=1, max_length=200)
    path: str
    subject_field: str = Field(min_length=1)
    tenure_start_field: str = Field(min_length=1)
    tenure_end_field: str = Field(min_length=1)
    attributes: dict[str, str] = Field(default_factory=dict)  # filter name -> column
    date_format: str = Field(min_length=1)
    max_bytes: PositiveInt
    max_rows: PositiveInt


class RosterInfo(Contract):
    """What analysts see of a roster: never rows."""

    id: str
    version: str
    authority: str
    attributes: tuple[str, ...]


Status = Literal["eligible", "unknown_tenure", "outside_tenure", "ineligible"]


@dataclass(frozen=True)
class Tenure:
    start: date | None
    end: date | None  # None: ongoing (when start is known)
    known: bool
    attributes: dict[str, str] = field(default_factory=dict)

    def covers(self, day: date) -> bool:
        return self.known and self.start <= day and (self.end is None or day <= self.end)


@dataclass(frozen=True)
class Roster:
    definition: RosterDefinition
    subjects: dict[str, tuple[Tenure, ...]]
    rows: int
    invalid_rows: tuple[int, ...]  # line numbers whose subject id is missing or not an opaque token

    def status(self, subject_id: str, as_of: date, filters: dict[str, tuple[str, ...]]) -> Status | None:
        """None: the subject is not in the roster."""
        tenures = self.subjects.get(subject_id)
        if tenures is None:
            return None
        if not all(t.known for t in tenures):
            return "unknown_tenure"  # conservative: any unknown tenure row excludes the subject
        covering = [t for t in tenures if t.covers(as_of)]
        if not covering:
            return "outside_tenure"
        if not any(all(t.attributes.get(k) in v for k, v in filters.items()) for t in covering):
            return "ineligible"
        return "eligible"

    def info(self) -> RosterInfo:
        d = self.definition
        return RosterInfo(id=d.id, version=d.version, authority=d.authority, attributes=tuple(sorted(d.attributes)))


def roster_dir(settings: Settings) -> Path:
    return settings.config_dir / "rosters"


def load_definition(settings: Settings, roster_id: str) -> RosterDefinition:
    if not _NAME.match(roster_id) or roster_id in {".", ".."}:
        raise RosterUnavailable("roster_not_found")
    try:
        raw = (roster_dir(settings) / f"{roster_id}.json").read_text(encoding="utf-8")
    except OSError:
        raise RosterUnavailable("roster_not_found") from None
    try:
        d = RosterDefinition.model_validate_json(raw)
    except ValueError:
        raise RosterUnavailable("roster_invalid") from None
    if d.id != roster_id:
        raise RosterUnavailable("roster_invalid")
    if not d.approved or not d.approved_by:
        raise RosterUnavailable("roster_not_approved")
    return d


def list_rosters(settings: Settings) -> list[RosterInfo]:
    """Approved, valid roster definitions (definitions only; files are not opened)."""
    out = []
    folder = roster_dir(settings)
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*.json")):
        try:
            d = load_definition(settings, p.stem)
        except RosterUnavailable:
            continue
        out.append(RosterInfo(id=d.id, version=d.version, authority=d.authority,
                              attributes=tuple(sorted(d.attributes))))
    return out


def _roster_path(d: RosterDefinition, settings: Settings) -> Path:
    if settings.import_dir is None:
        raise RosterUnavailable("import_dir_unset")
    path = Path(d.path)
    if not path.is_absolute():
        raise RosterUnavailable("roster_invalid")
    try:
        root, resolved = settings.import_dir.resolve(strict=True), path.resolve(strict=True)
    except OSError:
        raise RosterUnavailable("roster_file_unavailable") from None
    if not resolved.is_relative_to(root):
        raise RosterUnavailable("path_outside_import_dir")
    if not resolved.is_file():
        raise RosterUnavailable("roster_file_unavailable")
    return resolved


def _day(value: str, fmt: str) -> date | None:
    try:
        return datetime.strptime(value.strip(), fmt).date()
    except ValueError:
        return None


def load_roster(settings: Settings, roster_id: str) -> Roster:
    """Read the approved roster within its bounds. Raises RosterUnavailable."""
    d = load_definition(settings, roster_id)
    path = _roster_path(d, settings)
    with path.open("rb") as f:
        data = f.read(d.max_bytes + 1)
    if len(data) > d.max_bytes:
        raise RosterUnavailable("roster_too_large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RosterUnavailable("roster_invalid_encoding") from None
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    try:
        header = reader.fieldnames or []
        needed = {d.subject_field, d.tenure_start_field, d.tenure_end_field, *d.attributes.values()}
        if not needed <= set(header):
            raise RosterUnavailable("roster_columns_missing")
        subjects: dict[str, list[Tenure]] = {}
        invalid: list[int] = []
        rows = 0
        for row in reader:
            rows += 1
            if rows > d.max_rows:
                raise RosterUnavailable("roster_too_large")
            sid = (row.get(d.subject_field) or "").strip()
            if not SUBJECT_ID.match(sid):
                invalid.append(reader.line_num)
                continue
            start_raw, end_raw = (row.get(d.tenure_start_field) or "").strip(), \
                (row.get(d.tenure_end_field) or "").strip()
            start = _day(start_raw, d.date_format) if start_raw else None
            end = _day(end_raw, d.date_format) if end_raw else None
            known = start is not None and (not end_raw or end is not None)
            attrs = {k: (row.get(col) or "").strip() for k, col in d.attributes.items()}
            subjects.setdefault(sid, []).append(Tenure(start, end, known, attrs))
    except csv.Error:
        raise RosterUnavailable("roster_malformed") from None
    return Roster(d, {k: tuple(v) for k, v in subjects.items()}, rows, tuple(invalid))
