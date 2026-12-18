"""Analysis pipeline (04A): normalized pages -> Polars frames per UTC day window, optional DuckDB spill inside the
job scratch directory, windows committed with counts only; per-day features (counts, categorical keys) committed
with each window, durable for the job across attempts (21A-D1).

Planned runner (04B, multi-source, aggregate-first): argus.pipeline.planner (KIND "investigation.planned",
same Binder; SourceBinding.throttle and max_window_rows come from the source configuration).

Downstream (05A/06A), inside the same job:
    register(settings, binder)            # or Worker(runners={KIND: make_runner(settings, binder)})
    ...run(ctx, settings, binder)...      # processes and commits windows
    read_features(ctx).subject_days       # per source x subject x day: events (null on gaps), coverage state
"""

from .buffer import WindowBuffer
from .features import FEATURE_STAGE, Features, read_features
from .runner import (
    KIND,
    Binder,
    SourceBinding,
    bind_file_export,
    day_windows,
    make_runner,
    register,
    run,
    unbound,
)
from .schema import EVENT_SCHEMA, FRAME_VERSION, to_frame
from .throttle import Throttle, ThrottlePolicy

__all__ = [
    "EVENT_SCHEMA",
    "FEATURE_STAGE",
    "FRAME_VERSION",
    "KIND",
    "Binder",
    "Features",
    "SourceBinding",
    "Throttle",
    "ThrottlePolicy",
    "WindowBuffer",
    "bind_file_export",
    "day_windows",
    "make_runner",
    "read_features",
    "register",
    "run",
    "to_frame",
    "unbound",
]
