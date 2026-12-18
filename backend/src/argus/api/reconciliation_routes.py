"""Reconciliation (09C), read-only, from durable run state (argus.evaluation.reconcile); no source is contacted.

    GET /investigations/{job_id}/reconciliation      multi-source coverage of one run: omitted periods by source and
                                                     complete gaps, overlaps, unresolved identities, budgets, and
                                                     aggregate counts against detailed scans of the same windows
    GET /reconciliation/compare?a=&b=&limit=         two runs of one case over an identical authorized scope
                                                     (e.g. survey against exhaustive): differences per source x
                                                     subject x UTC day classified by cause

Case members only (load_in_scope: 404 otherwise, audited). Runs of different cases, or with different subjects,
sources or interval, are refused (409) with the differing fields listed; expired run data is refused too.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import ErrorEnvelope
from argus.db import audit
from argus.evaluation import reconcile as rc

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]


@router.get("/investigations/{job_id}/reconciliation")
def run_reconciliation(job_id: str, request: Request, conn: Conn, who: Reader) -> rc.RunReconciliation:
    load_in_scope(conn, who, "job", job_id, action="reconciliation.read")
    return rc.reconcile_run(conn, job_id, getattr(request.app.state, "identity_directory", None))


@router.get("/reconciliation/compare")
def compare_runs(request: Request, conn: Conn, who: Reader, a: Annotated[str, Query(min_length=1)],
                 b: Annotated[str, Query(min_length=1)],
                 limit: Annotated[int, Query(ge=0, le=5000)] = 500) -> rc.Comparison:
    load_in_scope(conn, who, "job", a, action="reconciliation.compare")
    load_in_scope(conn, who, "job", b, action="reconciliation.compare")
    if a == b:
        raise ApiError(422, "same_run", "choose two different runs to compare")
    try:
        result = rc.compare(conn, a, b, getattr(request.app.state, "identity_directory", None), limit)
    except rc.ScopeMismatch as e:
        audit(conn, who.user_id, "reconciliation.compare", "job", a, e.code)
        conn.commit()
        raise ApiError(409, e.code, "the runs cannot be compared: their authorized scope or data differ",
                       {"differences": e.differences}) from None
    audit(conn, who.user_id, "reconciliation.compare", "job", a, "granted")
    return result
