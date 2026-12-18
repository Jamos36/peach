"""Performance measurement (19A). See argus.perf.recorder (what is recorded) and argus.perf.report (the run
report and comparison); docs/perf/measurement.md for caveats and the site procedure.

Import-light on purpose: the worker and pipeline import `measure`, `observe`, `peak` and `measured_job` from
here; the report and routes are imported only by the API."""

from .recorder import (
    FRAME_BUFFER,
    PEAKS,
    SCRATCH_JOB,
    SCRATCH_TOTAL,
    Measurement,
    Recorder,
    current,
    measure,
    measured_job,
    observe,
    peak,
    percentile,
)

__all__ = ["FRAME_BUFFER", "PEAKS", "SCRATCH_JOB", "SCRATCH_TOTAL", "Measurement", "Recorder", "current", "measure",
           "measured_job", "observe", "peak", "percentile"]
