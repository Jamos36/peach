from enum import StrEnum

from pydantic import Field, NonNegativeFloat, NonNegativeInt, PositiveInt, model_validator

from .common import Contract, Interval, config_hash


class AnalysisMode(StrEnum):
    survey = "survey"
    deep = "deep"
    exhaustive = "exhaustive"
    custom = "custom"


class Budgets(Contract):
    """All limits optional. None means unset (no implied policy); site configuration supplies real values."""

    max_queries_per_source: NonNegativeInt | None = None
    max_transfer_bytes_per_source: NonNegativeInt | None = None
    max_rows: NonNegativeInt | None = None
    max_tokens: NonNegativeInt | None = None
    max_elapsed_seconds: NonNegativeFloat | None = None


class Retention(Contract):
    """Retention periods are site decisions; None means site policy applies."""

    findings_days: PositiveInt | None = None
    retained_evidence_days: PositiveInt | None = None


class RunPlan(Contract):
    """Approved scope of one run. Immutable; config_hash covers everything except run_id."""

    # Also the scratch directory name (<scratch_dir>/<run_id>), so it must be a plain path component.
    run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")
    purpose: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    scope_ref: str = Field(min_length=1)
    # Opaque subject ids selected from the approved scope for this run. Empty: the run names no subjects
    # itself (left out of the hash then, so plans written before this field keep their config_hash).
    subject_ids: tuple[str, ...] = ()
    interval: Interval
    source_ids: tuple[str, ...] = Field(min_length=1)
    modules: tuple[str, ...]
    analysis_mode: AnalysisMode
    budgets: Budgets = Budgets()
    retention: Retention = Retention()
    test: bool
    config_hash: str = ""

    @model_validator(mode="after")
    def _hash(self) -> "RunPlan":
        exclude = {"run_id", "config_hash"} | (set() if self.subject_ids else {"subject_ids"})
        expected = config_hash(self.model_dump(mode="json", exclude=exclude))
        if self.config_hash and self.config_hash != expected:
            raise ValueError("config_hash does not match plan content")
        object.__setattr__(self, "config_hash", expected)
        return self
