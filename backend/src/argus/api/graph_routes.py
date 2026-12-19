"""Relationship graph (14A): a case-scoped graph of one run, built on demand and never stored.

    GET /investigations/{job_id}/graph?anchor=&depth=&kinds=
        anchor: a node id (acct:<subject>, agent:<subject>, dev:..., res:..., model:..., obs:...); omitted: every
        run account as a seed. depth: hops, at most the configured max_depth (422 otherwise). kinds: comma-separated
        node kinds to expand into (the anchor is always kept).
    GET /investigations/{job_id}/graph/node/{node_id}?depth=&kinds=
        the neighborhood of one node (depth 1 by default).

Both answer nodes, edges (time range, sources, lineages, confidence basis), shared-infrastructure context labelled
"not evidence of collaboration", truncation counts and a table with the same nodes and edges.

Gate (records are read live): evidence.read -> case membership (404) -> graph module available (424) -> approved
scope re-checked when binding the run's sources (403 / expired). Inputs: the run's records inside the frozen
subjects, sources and interval (at most max_events, split across sources), the job's stored 12A review and 09A
summaries while they live. Nothing is stored: the graph is rebuilt per request. Identities outside the run are
never expanded: they are not nodes and appear only as counts on the node they touch; an anchor naming one is 404.
Site configuration: `app.state.graph_config` (`<config_dir>/graph.json`, approved envelope like analytics; None
reports config_unset).
"""

import asyncio
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request

from argus.aigov import AIReview
from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied
from argus.contracts import Contract, ErrorEnvelope, RunPlan
from argus.correlation import store as correlation_store
from argus.correlation.links import run_key
from argus.correlation.retrieve import retrieve
from argus.db import audit, list_sources, now_utc, ts
from argus.graph import NODE_KINDS, GraphConfig, Neighborhood, build, neighborhood, resolve_events
from argus.inference.scoped import open_scope
from argus.jobs.binding import SourceUnavailable, load_source
from argus.jobs.runners import _load_site_config
from argus.settings import Settings

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Evidence = Annotated[Principal, Depends(require("evidence.read"))]
GRAPH_FILE = "graph.json"
MODULE = "graph"


class GraphSiteConfig(Contract):
    approved: bool
    approved_by: str | None = None
    version: str
    config: GraphConfig


def load_graph_config(settings: Settings) -> GraphConfig | None:
    """The approved site graph configuration, or None (missing, not approved or invalid)."""
    return _load_site_config(settings, GRAPH_FILE, GraphSiteConfig, "graph")


class GraphView(Contract):
    job_id: str
    state: Literal["available", "expired", "config_unset"]
    reason: str | None = None
    graph: Neighborhood | None = None


def _kinds(kinds: str | None) -> set[str] | None:
    if not kinds:
        return None
    out = {k.strip() for k in kinds.split(",") if k.strip()}
    if not out or not out <= set(NODE_KINDS):
        raise ApiError(422, "invalid_kinds", "kinds must name node kinds", {"kinds": list(NODE_KINDS)})
    return out


def _review(conn: sqlite3.Connection, job_id: str) -> AIReview | None:
    row = conn.execute("SELECT record_json FROM aigov_reviews WHERE job_id = ? AND (expires_at IS NULL OR "
                       "expires_at > ?)", (job_id, ts(now_utc()))).fetchone()
    return AIReview.model_validate(json.loads(row[0])["review"]) if row else None


def _namespaces(conn: sqlite3.Connection, plan: RunPlan) -> dict[str, str | None]:
    """source -> identity namespace, None for direct sources; directory sources without a namespace are left out."""
    out: dict[str, str | None] = {}
    for source_id in plan.source_ids:
        opts = load_source(conn, source_id).options
        if opts.get("subject_identity") == "direct":
            out[source_id] = None
        elif isinstance(ns := opts.get("identity_namespace"), str):
            out[source_id] = ns
    return out


def _graph(job_id: str, request: Request, conn: sqlite3.Connection, who: Principal, anchor: str | None,
           depth: int, kinds: str | None) -> GraphView:
    row = load_in_scope(conn, who, "job", job_id, action="graph.expand")
    state = request.app.state.registry.states.get(MODULE)
    if state is None or state.status.value != "available":
        raise ApiError(424, "module_unavailable", "the graph module is not available", {"module": MODULE})
    cfg: GraphConfig | None = getattr(request.app.state, "graph_config", None)
    if cfg is None:
        return GraphView(job_id=job_id, state="config_unset")
    if depth > cfg.max_depth:
        raise ApiError(422, "depth_too_large", "depth exceeds the configured maximum", {"max_depth": cfg.max_depth})
    wanted = _kinds(kinds)
    plan = RunPlan.model_validate_json(row["plan_json"])
    if runs._run_data_expired(conn, row):
        return GraphView(job_id=job_id, state="expired", reason="run_data_expired")
    provider = getattr(request.app.state, "identity_directory", None)
    try:
        scope = open_scope(conn, plan, row["case_id"], request.app.state.settings,
                           factory=request.app.state.adapter_factory, directory=provider)
    except ScopeDenied as e:
        if e.code == "scope_expired":
            return GraphView(job_id=job_id, state="expired", reason=e.code)
        raise runs._deny(conn, who, "graph.expand", plan.scope_ref, e.code) from None
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "a source of this run cannot be used with its current configuration") from None
    namespaces = _namespaces(conn, plan)
    review, correlations = _review(conn, job_id), correlation_store.load_all(conn, job_id)
    derived = {c.id: v for c in list_sources(conn) if isinstance(v := c.options.get("derived_from"), str)}
    audit(conn, who.user_id, "graph.expand", "job", job_id, "granted")
    conn.commit()  # no write lock while sources are read

    async def read():
        try:
            return await retrieve(scope, plan.interval, cfg.max_events, cfg.source_timeout_seconds)
        finally:
            await scope.release()

    events, reads = asyncio.run(read())
    directory = provider() if provider else None
    frame = resolve_events(events, namespaces, directory, plan.subject_ids, cfg)
    g = build(frame, cfg, subjects=plan.subject_ids, interval=plan.interval,
              salt=run_key(request.app.state.settings, plan.run_id, "graph"), derived_from=derived, review=review, correlations=correlations, sources=reads)
    if anchor is not None and anchor not in {n.node_id for n in g.nodes}:
        raise ApiError(404, "node_not_found", "no such node in this run's graph")
    return GraphView(job_id=job_id, state="available",
                     graph=neighborhood(g, cfg, anchor, depth, wanted))  # type: ignore[arg-type]


@router.get("/investigations/{job_id}/graph")
def job_graph(job_id: str, request: Request, conn: Conn, who: Evidence,
              anchor: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
              depth: Annotated[int, Query(ge=0)] = 1,
              kinds: Annotated[str | None, Query(max_length=200)] = None) -> GraphView:
    return _graph(job_id, request, conn, who, anchor, depth, kinds)


@router.get("/investigations/{job_id}/graph/node/{node_id}")
def node_neighborhood(job_id: str, node_id: str, request: Request, conn: Conn, who: Evidence,
                      depth: Annotated[int, Query(ge=0)] = 1,
                      kinds: Annotated[str | None, Query(max_length=200)] = None) -> GraphView:
    return _graph(job_id, request, conn, who, node_id, depth, kinds)
