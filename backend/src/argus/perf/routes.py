"""Performance report routes (19A). Case members only (load_in_scope: 404 otherwise, audited).

    GET /investigations/{job_id}/performance     limits vs measured actuals, stages, attempts, checkpoint status
    GET /performance/compare?a=<job>&b=<job>     two measured runs side by side (e.g. short vs long window under the
                                                 same budget); 409 not_measured when either never ran measured
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from argus.api.errors import ApiError
from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import ErrorEnvelope

from .report import PerformanceComparison, PerformanceReport, build_report, cgroup_memory_limit, compare

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
JobId = Annotated[str, Query(min_length=1, max_length=128)]


@router.get("/investigations/{job_id}/performance")
def performance(job_id: str, request: Request, conn: Conn, who: Reader) -> PerformanceReport:
    row = load_in_scope(conn, who, "job", job_id)
    return build_report(conn, row, request.app.state.settings, cgroup_memory_limit())


@router.get("/performance/compare")
def performance_compare(a: JobId, b: JobId, request: Request, conn: Conn, who: Reader) -> PerformanceComparison:
    rows = [load_in_scope(conn, who, "job", j) for j in (a, b)]
    limit = cgroup_memory_limit()
    reports = [build_report(conn, r, request.app.state.settings, limit) for r in rows]
    missing = [r.job_id for r in reports if not r.measured]
    if missing:
        raise ApiError(409, "not_measured", "a compared run has no measured attempt", {"job_ids": missing})
    return compare(*reports)
