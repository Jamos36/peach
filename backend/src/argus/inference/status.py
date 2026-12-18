"""Stored probe outcomes and per-task route readiness (no network, no Pydantic AI import)."""

import json
import sqlite3
from typing import Literal

from argus.contracts import Contract, UtcDatetime
from argus.db import now_utc, ts

from .config import KNOWN_TASKS, ModelProvider
from .errors import InferenceError
from .routing import Route, load_providers, resolve_routes

__all__ = ["LastProbe", "ProbeResult", "RouteStatus", "TaskStatus", "last_probes", "load_providers",
           "record_probe", "task_status"]


class ProbeResult(Contract):
    outcome: Literal["connected", "failed", "unavailable"]
    code: str | None = None
    message: str | None = None
    latency_ms: int | None = None              # endpoint listing / health request, measured
    models_listed: int | None = None           # openai_compatible only
    missing_models: tuple[str, ...] = ()       # assigned or fallback models the endpoint does not list
    structured_output: Literal["ok", "failed", "not_run"] = "not_run"


# Persistence (migration 0004) ------------------------------------------------------------------------------

def record_probe(conn: sqlite3.Connection, provider_id: str, result: ProbeResult) -> None:
    detail = result.model_dump_json(include={"latency_ms", "models_listed", "missing_models", "structured_output"})
    conn.execute("INSERT INTO model_provider_tests (provider_id, outcome, code, message, detail_json, tested_at) "
                 "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (provider_id) DO UPDATE SET outcome = excluded.outcome, "
                 "code = excluded.code, message = excluded.message, detail_json = excluded.detail_json, "
                 "tested_at = excluded.tested_at",
                 (provider_id, result.outcome, result.code, result.message, detail, ts(now_utc())))


class LastProbe(Contract):
    state: Literal["saved", "connected", "failed", "unavailable"]  # saved: not tested since the last save
    code: str | None = None
    message: str | None = None
    checked_at: UtcDatetime | None = None
    result: ProbeResult | None = None


def last_probes(conn: sqlite3.Connection) -> dict[str, LastProbe]:
    out = {}
    for r in conn.execute("SELECT p.id, p.updated_at, t.outcome, t.code, t.message, t.detail_json, t.tested_at "
                          "FROM model_providers p LEFT JOIN model_provider_tests t ON t.provider_id = p.id"):
        if r[6] is None or r[6] < r[1]:
            out[r[0]] = LastProbe(state="saved")
        else:
            result = ProbeResult(outcome=r[2], code=r[3], message=r[4], **json.loads(r[5]))
            out[r[0]] = LastProbe(state=r[2], code=r[3], message=r[4], checked_at=r[6], result=result)
    return out


# Readiness per task ----------------------------------------------------------------------------------------

class RouteStatus(Contract):
    provider: str
    model: str
    probe: Literal["saved", "connected", "failed", "unavailable"]
    probe_code: str | None = None


class TaskStatus(Contract):
    task: str
    state: Literal["configured", "not_configured", "ambiguous"]
    primary: RouteStatus | None = None
    fallback: RouteStatus | None = None  # explicitly approved fallback, if any


def task_status(providers: list[ModelProvider], probes: dict[str, LastProbe]) -> list[TaskStatus]:
    tasks = sorted(set(KNOWN_TASKS).union(*(p.assignments.keys() for p in providers)))

    def view(route: Route) -> RouteStatus:
        last = probes.get(route.provider.id, LastProbe(state="saved"))
        return RouteStatus(provider=route.provider.id, model=route.model_name, probe=last.state,
                           probe_code=last.code)

    out = []
    for task in tasks:
        try:
            routes = resolve_routes(task, providers)
        except InferenceError as exc:
            out.append(TaskStatus(task=task, state="ambiguous" if exc.code == "route_ambiguous"
                                  else "not_configured"))
            continue
        out.append(TaskStatus(task=task, state="configured", primary=view(routes[0]),
                              fallback=view(routes[1]) if len(routes) > 1 else None))
    return out
