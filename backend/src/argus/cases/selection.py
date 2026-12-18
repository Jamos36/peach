"""Subject selection (05B): pasted ids, CSV lists, eligible random samples, templates, existing cases and
authenticated external alerts -> a durable SelectionRecord (approval and audit artifact).

Every method ends in the same shape: raw entries, unique valid ids, duplicates removed, exclusions with reasons
and the resulting opaque subject ids (sorted). Nothing widens: an id outside the restricting scope, outside the
roster, with unknown tenure or failing the filters is excluded and reported, never replaced or substituted.

Random samples draw without replacement from the sorted eligible ids with `random.Random(seed).sample`, so the
same roster, as-of date, filters, size and seed reproduce the same sample. A shortage (fewer eligible than
requested) is recorded; the sample is never widened to make up the number.

A selection creates no work by itself. A run needs a scope approved for its subjects (request it from the
selection) and an analyst launch (argus.api.selections).
"""

import csv
import io
import json
import random
import re
import secrets
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import Field

from argus.contracts import Contract, Interval, UtcDatetime
from argus.db import now_utc, ts

from .roster import SUBJECT_ID, Roster
from .scopes import get_scope

# Engineering bounds of the request itself (not site policy). Beyond them the input is refused whole.
MAX_SUBJECTS = 1000  # same as the scope request limit: a larger selection could never be approved as one scope
MAX_TEXT_CHARS = 200_000
MAX_CSV_BYTES = 1_000_000
MAX_CSV_ROWS = 20_000
LIST_CAP = 200  # ids or row numbers listed per exclusion reason; the count is always exact


class Method(StrEnum):
    pasted = "pasted"
    csv = "csv"
    random_sample = "random_sample"
    template = "template"
    existing_case = "existing_case"
    external_alert = "external_alert"


class Reason(StrEnum):
    invalid_id = "invalid_id"  # not an opaque token; the value is never echoed
    malformed_row = "malformed_row"  # CSV row with the wrong shape
    not_in_scope = "not_in_scope"  # outside the restricting approved scope
    unresolved_identity = "unresolved_identity"  # not in the authoritative roster
    unknown_tenure = "unknown_tenure"
    outside_tenure = "outside_tenure"  # known tenure not covering the as-of date
    ineligible = "ineligible"  # tenure covers the date, eligibility filters do not match
    invalid_roster_row = "invalid_roster_row"  # roster line without a usable subject id


class Exclusion(Contract):
    reason: Reason
    count: int
    subject_ids: tuple[str, ...] = ()  # up to LIST_CAP, where listing ids is meaningful
    rows: tuple[int, ...] = ()  # input line numbers, up to LIST_CAP


class RosterRef(Contract):
    id: str
    version: str
    authority: str
    rows: int


class ExternalRef(Contract):
    integration_id: str
    alert_id: str
    time_hint: Interval | None = None


class SelectionRecord(Contract):
    method: Method
    origin: Literal["analyst", "external"]
    raw_count: int  # entries submitted (list methods) or distinct roster subjects considered (random sample)
    unique_count: int  # distinct valid ids among them
    duplicates_removed: int
    exclusions: tuple[Exclusion, ...]
    subject_ids: tuple[str, ...]
    # Random sample
    seed: int | None = None
    as_of: date | None = None
    filters: dict[str, tuple[str, ...]] | None = None
    sample_size: int | None = None
    eligible_count: int | None = None
    shortage: int | None = None  # requested - selected when fewer were eligible; 0 when filled
    roster: RosterRef | None = None
    # Provenance
    csv_column: str | None = None
    restrict_scope_id: str | None = None
    template_id: str | None = None
    template_method: str | None = None
    source_case_id: str | None = None
    source_scope_ids: tuple[str, ...] | None = None
    external: ExternalRef | None = None


class Selection(SelectionRecord):
    selection_id: str
    case_id: str
    status: Literal["draft", "scope_requested", "launched"]
    scope_id: str | None
    job_id: str | None
    created_by: str | None
    created_at: UtcDatetime


class SelectionError(Exception):
    """Refused input. `code` is a stable machine code; submitted values are never carried."""

    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code, self.status = code, status


# Building blocks -------------------------------------------------------------------------------------------

class _Builder:
    def __init__(self):
        self.raw = 0
        self.valid: list[str] = []
        self.excluded: dict[Reason, tuple[int, list[str], list[int]]] = {}

    def exclude(self, reason: Reason, subject_id: str | None = None, row: int | None = None) -> None:
        count, ids, rows = self.excluded.get(reason, (0, [], []))
        if subject_id is not None and len(ids) < LIST_CAP:
            ids.append(subject_id)
        if row is not None and len(rows) < LIST_CAP:
            rows.append(row)
        self.excluded[reason] = (count + 1, ids, rows)

    def add(self, token: str, row: int | None = None) -> None:
        self.raw += 1
        if SUBJECT_ID.match(token):
            self.valid.append(token)
        else:
            self.exclude(Reason.invalid_id, row=row)

    def unique(self) -> list[str]:
        return sorted(set(self.valid))

    def exclusions(self) -> tuple[Exclusion, ...]:
        return tuple(Exclusion(reason=r, count=c, subject_ids=tuple(ids), rows=tuple(rows))
                     for r, (c, ids, rows) in sorted(self.excluded.items()))


def split_pasted(text: str) -> list[str]:
    if len(text) > MAX_TEXT_CHARS:
        raise SelectionError("input_too_large", 413)
    return [t for t in re.split(r"[\s,;]+", text) if t]


def parse_csv(text: str, column: str | None, b: _Builder) -> None:
    """Single-column list without header (column None) or the named column of a headed file."""
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise SelectionError("csv_too_large", 413)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        index = None
        if column is not None:
            header = [h.strip() for h in next(reader, [])]
            if header.count(column) != 1:
                raise SelectionError("csv_column_missing")
            index, width = header.index(column), len(header)
        rows = 0
        for line in reader:
            if not line or all(not v.strip() for v in line):
                continue
            rows += 1
            if rows > MAX_CSV_ROWS:
                raise SelectionError("csv_too_many_rows", 413)
            if index is None:
                if len(line) != 1:
                    b.raw += 1
                    b.exclude(Reason.malformed_row, row=reader.line_num)
                    continue
                b.add(line[0].strip(), reader.line_num)
            else:
                if len(line) != width:
                    b.raw += 1
                    b.exclude(Reason.malformed_row, row=reader.line_num)
                    continue
                b.add(line[index].strip(), reader.line_num)
    except csv.Error:
        raise SelectionError("csv_malformed") from None


def _restrict(ids: list[str], scope_ids: set[str] | None, b: _Builder, list_ids: bool = True) -> list[str]:
    if scope_ids is None:
        return ids
    out = []
    for s in ids:
        if s in scope_ids:
            out.append(s)
        else:
            b.exclude(Reason.not_in_scope, s if list_ids else None)
    return out


def _check_roster(ids: list[str], roster: Roster, as_of: date, filters: dict[str, tuple[str, ...]],
                  b: _Builder, list_ids: bool = True) -> list[str]:
    out = []
    for s in ids:
        status = roster.status(s, as_of, filters)
        if status is None:
            b.exclude(Reason.unresolved_identity, s if list_ids else None)
        elif status == "eligible":
            out.append(s)
        else:
            b.exclude(Reason(status), s if (list_ids or status == "unknown_tenure") else None)
    return out


def _check_filters(roster: Roster | None, filters: dict[str, tuple[str, ...]]) -> None:
    if filters and roster is None:
        raise SelectionError("roster_required")
    if roster is not None and not set(filters) <= set(roster.definition.attributes):
        raise SelectionError("unknown_filter")


def _roster_ref(roster: Roster) -> RosterRef:
    d = roster.definition
    return RosterRef(id=d.id, version=d.version, authority=d.authority, rows=roster.rows)


def _finish(b: _Builder, ids: list[str], **fields) -> SelectionRecord:
    if len(ids) > MAX_SUBJECTS:
        raise SelectionError("too_many_subjects")
    unique = b.unique()
    return SelectionRecord(raw_count=b.raw, unique_count=len(unique), duplicates_removed=len(b.valid) - len(unique),
                           exclusions=b.exclusions(), subject_ids=tuple(sorted(ids)), **fields)


# Methods ---------------------------------------------------------------------------------------------------

def from_list(tokens: Iterable[tuple[str, int | None]] | None, *, method: Method, origin: str = "analyst",
              builder: _Builder | None = None, scope_ids: set[str] | None = None, roster: Roster | None = None,
              as_of: date | None = None, filters: dict[str, tuple[str, ...]] | None = None,
              **fields) -> SelectionRecord:
    """Pasted, CSV, list-template, existing-case and external lists: dedup, then scope, then roster checks."""
    b = builder or _Builder()
    for token, row in tokens or ():
        b.add(token, row)
    filters = filters or {}
    _check_filters(roster, filters)
    if roster is not None and as_of is None:
        raise SelectionError("as_of_required")
    ids = _restrict(b.unique(), scope_ids, b)
    if roster is not None:
        ids = _check_roster(ids, roster, as_of, filters, b)
        fields.update(roster=_roster_ref(roster), as_of=as_of, filters=filters or None)
    return _finish(b, ids, method=method, origin=origin, **fields)


def random_sample(roster: Roster, *, as_of: date, sample_size: int, filters: dict[str, tuple[str, ...]] | None,
                  seed: int | None, scope_ids: set[str] | None = None, method: Method = Method.random_sample,
                  **fields) -> SelectionRecord:
    """Eligible subjects of the roster as of a date (and inside the restricting scope), sampled without
    replacement. Unknown tenure is excluded and its ids listed; other exclusions are counted."""
    if not 1 <= sample_size <= MAX_SUBJECTS:
        raise SelectionError("sample_size_invalid")
    filters = filters or {}
    _check_filters(roster, filters)
    seed = secrets.randbelow(2**63) if seed is None else seed
    b = _Builder()
    population = sorted(roster.subjects)
    b.raw = len(population)
    b.valid = list(population)
    if roster.invalid_rows:  # roster lines that could not be sampled from: reported by line number
        b.excluded[Reason.invalid_roster_row] = (len(roster.invalid_rows), [], list(roster.invalid_rows[:LIST_CAP]))
    candidates = _restrict(population, scope_ids, b, list_ids=False)
    eligible = sorted(_check_roster(candidates, roster, as_of, filters, b, list_ids=False))
    chosen = random.Random(seed).sample(eligible, min(sample_size, len(eligible)))
    return _finish(b, chosen, method=method, origin="analyst", seed=seed, as_of=as_of, filters=filters or None,
                   sample_size=sample_size, eligible_count=len(eligible), shortage=sample_size - len(chosen),
                   roster=_roster_ref(roster), **fields)


def approved_scope_subjects(conn: sqlite3.Connection, case_id: str, scope_id: str | None
                            ) -> tuple[list[tuple[str, None]], tuple[str, ...]]:
    """(subject entries, scope ids) of the case's approved scopes, or of one approved scope of the case."""
    if scope_id is not None:
        s = get_scope(conn, scope_id)
        if s is None or s.case_id != case_id:
            raise SelectionError("scope_not_found", 404)
        if s.approved_by is None:
            raise SelectionError("scope_not_approved", 409)
        scopes = [s]
    else:
        rows = conn.execute("SELECT id FROM scopes WHERE case_id = ? AND approved_by IS NOT NULL "
                            "ORDER BY requested_at, id", (case_id,)).fetchall()
        scopes = [get_scope(conn, r[0]) for r in rows]
        if not scopes:
            raise SelectionError("no_approved_scope", 409)
    return [(sid, None) for s in scopes for sid in s.subject_ids], tuple(s.scope_id for s in scopes)


def restricting_scope(conn: sqlite3.Connection, case_id: str, scope_id: str | None,
                      now: datetime | None = None) -> set[str] | None:
    """Subject ids of an approved, unexpired scope of the case (None when no scope restricts the selection)."""
    if scope_id is None:
        return None
    s = get_scope(conn, scope_id, now)
    if s is None or s.case_id != case_id:
        raise SelectionError("scope_not_found", 404)
    if s.status != "approved":
        raise SelectionError(f"scope_{s.status if s.status == 'expired' else 'not_approved'}", 409)
    return set(s.subject_ids)


# Storage ---------------------------------------------------------------------------------------------------

def save(conn: sqlite3.Connection, case_id: str, record: SelectionRecord, created_by: str | None,
         now: datetime | None = None) -> Selection:
    selection_id = f"sel-{uuid.uuid4().hex}"
    ext = record.external
    conn.execute("INSERT INTO selections (id, case_id, method, origin, record_json, integration_id, "
                 "external_alert_id, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (selection_id, case_id, record.method.value, record.origin, record.model_dump_json(),
                  ext.integration_id if ext else None, ext.alert_id if ext else None, created_by,
                  ts(now or now_utc())))
    return get(conn, selection_id)


def to_selection(row: sqlite3.Row) -> Selection:
    record = json.loads(row["record_json"])
    status = "launched" if row["job_id"] else "scope_requested" if row["scope_id"] else "draft"
    return Selection(**record, selection_id=row["id"], case_id=row["case_id"], status=status,
                     scope_id=row["scope_id"], job_id=row["job_id"], created_by=row["created_by"],
                     created_at=row["created_at"])


def get(conn: sqlite3.Connection, selection_id: str) -> Selection | None:
    row = conn.execute("SELECT * FROM selections WHERE id = ?", (selection_id,)).fetchone()
    return to_selection(row) if row else None


def find_external(conn: sqlite3.Connection, integration_id: str, alert_id: str) -> Selection | None:
    row = conn.execute("SELECT * FROM selections WHERE integration_id = ? AND external_alert_id = ?",
                       (integration_id, alert_id)).fetchone()
    return to_selection(row) if row else None


def list_for_user(conn: sqlite3.Connection, user_id: str, case_id: str | None = None) -> list[Selection]:
    sql = ("SELECT s.* FROM selections s JOIN case_members m ON m.case_id = s.case_id WHERE m.user_id = ?"
           + (" AND s.case_id = ?" if case_id else "") + " ORDER BY s.created_at DESC, s.id")
    return [to_selection(r) for r in conn.execute(sql, (user_id, case_id) if case_id else (user_id,))]


# Templates -------------------------------------------------------------------------------------------------

class RandomTemplateParams(Contract):
    roster_id: str
    sample_size: int = Field(ge=1, le=MAX_SUBJECTS)
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class ListTemplateParams(Contract):
    subject_ids: tuple[str, ...] = Field(min_length=1, max_length=MAX_SUBJECTS)


class Template(Contract):
    template_id: str
    name: str
    method: Literal["random_sample", "pasted"]
    params: RandomTemplateParams | ListTemplateParams
    case_id: str | None
    created_by: str
    created_at: UtcDatetime


def save_template(conn: sqlite3.Connection, name: str, method: str, params: Contract, case_id: str | None,
                  created_by: str, now: datetime | None = None) -> Template:
    template_id = f"tpl-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO selection_templates (id, name, method, params_json, case_id, created_by, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (template_id, name, method, params.model_dump_json(), case_id,
                                                  created_by, ts(now or now_utc())))
    return get_template(conn, template_id)


def _to_template(row: sqlite3.Row) -> Template:
    model = RandomTemplateParams if row["method"] == "random_sample" else ListTemplateParams
    return Template(template_id=row["id"], name=row["name"], method=row["method"],
                    params=model.model_validate_json(row["params_json"]), case_id=row["case_id"],
                    created_by=row["created_by"], created_at=row["created_at"])


def get_template(conn: sqlite3.Connection, template_id: str) -> Template | None:
    row = conn.execute("SELECT * FROM selection_templates WHERE id = ?", (template_id,)).fetchone()
    return _to_template(row) if row else None


def list_templates(conn: sqlite3.Connection, user_id: str) -> list[Template]:
    """Random-sample templates (no subject data) and list templates of the user's cases."""
    rows = conn.execute("SELECT t.* FROM selection_templates t WHERE t.case_id IS NULL OR EXISTS (SELECT 1 FROM "
                        "case_members m WHERE m.case_id = t.case_id AND m.user_id = ?) ORDER BY t.name, t.id",
                        (user_id,))
    return [_to_template(r) for r in rows]
