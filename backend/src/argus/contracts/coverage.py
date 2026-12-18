from enum import StrEnum

from pydantic import model_validator

from .common import Contract, Count, Interval


class CoverageState(StrEnum):
    available = "available"
    absent = "absent"
    unauthorized = "unauthorized"
    failed = "failed"
    truncated = "truncated"
    sampled = "sampled"
    examined = "examined"
    unknown = "unknown"


class CoverageRecord(Contract):
    """Coverage of source x subject x interval x analysis stage. Unknown counts are None."""

    source_id: str
    subject_ref: str | None
    interval: Interval
    stage: str
    state: CoverageState
    processed_records: Count = None  # unique records passed through the stage
    model_input_records: Count = None  # records given directly to a model
    sampling_policy: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _sampled_needs_policy(self) -> "CoverageRecord":
        if self.state is CoverageState.sampled and not self.sampling_policy:
            raise ValueError("sampled coverage must name its sampling_policy")
        return self
