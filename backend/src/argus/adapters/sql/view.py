"""Approved SQL view definitions and the only query templates the adapter runs.

Queries are built from fixed templates over validated, dialect-quoted identifiers; every value (subjects,
interval bounds, cursor keys, limits) is a bound parameter. There is no free-form or model-generated SQL.
"""

from datetime import datetime

from pydantic import Field, PositiveInt, field_validator, model_validator

from argus.contracts import Contract

from ..common import FieldMapping
from .dialects import Dialect, DialectName, ident


class ApprovedView(Contract):
    """An operator-approved view: relation, dialect and column mapping (FieldMapping carries id, version,
    approval, subject and timestamp columns and timezone semantics).

    Timestamp column: a native temporal type. With `mapping.timestamps_carry_offset` it must be timezone-aware
    (e.g. timestamptz); with `mapping.timezone` its naive values are wall-clock time in that zone.
    Tiebreaker column: NOT NULL and unique per row; it orders equal timestamps and locates evidence.
    """

    dialect: DialectName
    relation: str = Field(min_length=1)  # "view" or "schema.view"
    mapping: FieldMapping
    tiebreaker_column: str
    max_page_size: PositiveInt = Field(le=10_000)

    @field_validator("relation")
    @classmethod
    def _relation(cls, v: str) -> str:
        parts = v.split(".")
        if len(parts) > 2:
            raise ValueError("relation must be view or schema.view")
        for p in parts:
            ident(p)
        return v

    @model_validator(mode="after")
    def _columns(self) -> "ApprovedView":
        for c in self.columns:
            ident(c)
        return self

    @property
    def columns(self) -> tuple[str, ...]:
        """Selected columns in a fixed order."""
        return tuple(sorted(self.mapping.columns | {self.tiebreaker_column}))

    @property
    def approved(self) -> bool:
        return self.mapping.approved and bool(self.mapping.approved_by)


Params = list[object]
Key = tuple[datetime, object]  # (raw timestamp value, tiebreaker value) of the last row returned


class Templates:
    """SQL text for one view in one dialect."""

    def __init__(self, view: ApprovedView, dialect: Dialect):
        self.v, self.d = view, dialect
        q = dialect.quote
        self.rel = q(view.relation)
        self.ts, self.subj, self.tb = (
            q(view.mapping.timestamp_field),
            q(view.mapping.subject_field),
            q(view.tiebreaker_column),
        )
        self.select = ", ".join(q(c) for c in view.columns)

    def _scope(self, subjects: tuple[str, ...], lo: datetime, hi: datetime) -> tuple[str, Params]:
        ph = self.d.placeholder
        marks = ", ".join([ph] * len(subjects))
        sql = (
            f" WHERE {self.subj} IN ({marks}) AND {self.ts} >= {ph} AND {self.ts} < {ph}"
            f" AND {self.tb} IS NOT NULL"
        )
        return sql, [*subjects, lo, hi]

    def page(
        self, subjects: tuple[str, ...], lo: datetime, hi: datetime, after: Key | None, limit: int
    ) -> tuple[str, Params]:
        where, params = self._scope(subjects, lo, hi)
        if after is not None:
            ph = self.d.placeholder
            where += f" AND ({self.ts} > {ph} OR ({self.ts} = {ph} AND {self.tb} > {ph}))"
            params += [after[0], after[0], after[1]]
        sql = f"SELECT {self.select} FROM {self.rel}{where} ORDER BY {self.ts}, {self.tb}{self.d.limit()}"
        return sql, [*params, limit]

    def count(self, subjects: tuple[str, ...], lo: datetime, hi: datetime) -> tuple[str, Params]:
        where, params = self._scope(subjects, lo, hi)
        return f"SELECT COUNT(*) FROM {self.rel}{where}", params

    def snapshot(self, subjects: tuple[str, ...], lo: datetime, hi: datetime) -> tuple[str, Params]:
        where, params = self._scope(subjects, lo, hi)
        return f"SELECT COUNT(*), MIN({self.tb}), MAX({self.tb}), MAX({self.ts}) FROM {self.rel}{where}", params

    def floor(self) -> tuple[str, Params]:
        """Earliest timestamp of the whole view (retention floor, 04D): one MIN, no subject or interval filter,
        no record values."""
        return f"SELECT MIN({self.ts}) FROM {self.rel} WHERE {self.tb} IS NOT NULL", []

    def count_by_subject(self, subjects: tuple[str, ...], lo: datetime, hi: datetime) -> tuple[str, Params]:
        where, params = self._scope(subjects, lo, hi)
        return f"SELECT {self.subj}, COUNT(*) FROM {self.rel}{where} GROUP BY {self.subj}", params

    def lookup(
        self, subjects: tuple[str, ...], lo: datetime, hi: datetime, key: object
    ) -> tuple[str, Params]:
        where, params = self._scope(subjects, lo, hi)
        ph = self.d.placeholder
        sql = f"SELECT {self.select} FROM {self.rel}{where} AND {self.tb} = {ph}{self.d.limit()}"
        return sql, [*params, key, 2]

    def probe(self) -> str:
        """Column names without reading rows (no parameters)."""
        return f"SELECT * FROM {self.rel} WHERE 1 = 0"


class ViewCheck(Contract):
    """Result of checking a view's actual columns against its mapping before approval."""

    ok: bool
    missing: tuple[str, ...]  # mapped columns the view does not expose (exact, case-sensitive)
    case_mismatch: tuple[str, ...] = ()  # missing columns present under different letter case
    available: tuple[str, ...]


def check_columns(view: ApprovedView, actual: list[str]) -> ViewCheck:
    present = set(actual)
    missing = tuple(c for c in view.columns if c not in present)
    folded = {a.lower() for a in actual}
    return ViewCheck(
        ok=not missing,
        missing=missing,
        available=tuple(actual),
        case_mismatch=tuple(c for c in missing if c.lower() in folded),
    )
