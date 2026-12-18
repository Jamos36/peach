"""Bounded exploration of ordinary-looking periods (08B) under a recorded sampling policy.

A unit is one subject x source x UTC day that the pipeline fully examined (every committed window of that day in
state `examined`, per-subject coverage from checkpoint_subjects), with at least `min_events` events, and outside
every candidate window of that subject (candidates are reviewed as candidates, never as exploration). The
eligible units are the denominator; days not examined and candidate days are counted as excluded, never sampled.

Draw (method STRATIFIED): units are grouped into strata (UTC weekday and/or source, as configured); each stratum
is shuffled with its own generator seeded from (seed, stratum); units are taken round-robin over the sorted strata
until `max_windows` or the eligible units run out. The seed is recorded (configured, or derived from the run id),
so the same inputs give the same sample. Exploration windows are labeled `exploration`, never `candidate`, and are
temporary like candidates: the record expires with the run's checkpoints.
"""

import hashlib
import random
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal

from pydantic import NonNegativeInt, PositiveInt

from argus.contracts import Contract, Interval

if TYPE_CHECKING:  # candidates imports this module's config through coverage
    from .candidates import Candidate

METHOD = "stratified_round_robin/1"
Stratum = Literal["weekday", "source"]


class ExplorationConfig(Contract):
    """Site configuration (P-007: no defaults)."""

    max_windows: PositiveInt  # bounded sample size
    min_events: NonNegativeInt  # a unit needs at least this many examined events
    strata: tuple[Stratum, ...]  # empty: one stratum
    review_max: NonNegativeInt  # sampled windows a model may review in the background pass (0: none)
    seed: int | None = None  # None: derived from the run id (recorded either way)


class Unit(Contract):
    subject_ref: str
    source_id: str
    day: date
    events: int


class ExplorationWindow(Contract):
    window_id: str
    label: Literal["exploration"] = "exploration"
    subject_ref: str
    source_id: str
    period: Interval
    stratum: str
    events: int  # examined events of the unit (pipeline count)


class StratumCount(Contract):
    stratum: str
    eligible: int
    sampled: int


class ExplorationSample(Contract):
    job_id: str
    method: str
    seed: int
    seed_source: Literal["config", "run_id"]
    config: ExplorationConfig
    eligible: int  # denominator: ordinary examined units
    excluded_candidate: int  # examined units inside a candidate window
    excluded_not_examined: int  # units with a committed window not fully examined (gaps, truncation...)
    excluded_below_min_events: int
    strata: tuple[StratumCount, ...]
    windows: tuple[ExplorationWindow, ...]


def derived_seed(run_id: str) -> int:
    return int.from_bytes(hashlib.sha256(f"exploration|{run_id}".encode()).digest()[:8], "big")


def window_id(job_id: str, u: Unit) -> str:
    raw = f"{job_id}|{u.subject_ref}|{u.source_id}|{u.day.isoformat()}"
    return "expl-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _start(d: date) -> datetime:
    return datetime.combine(d, time(), UTC)


def _stratum(u: Unit, strata: tuple[Stratum, ...]) -> str:
    parts = [f"weekday:{u.day.strftime('%a').lower()}" if s == "weekday" else f"source:{u.source_id}"
             for s in strata]
    return "|".join(parts) or "all"


def subject_units(conn: sqlite3.Connection, job_id: str) -> tuple[list[Unit], int]:
    """(fully examined units with their events, units with any committed window not examined) from per-subject
    window coverage (05C, checkpoint_subjects)."""
    rows = conn.execute("SELECT source_id, substr(window_start, 1, 10) AS day, subject_ref, "
                        "sum(state = 'examined') = count(*) AS ok, sum(events) AS events "
                        "FROM checkpoint_subjects WHERE job_id = ? GROUP BY 1, 2, 3", (job_id,)).fetchall()
    ok = [Unit(subject_ref=r["subject_ref"], source_id=r["source_id"], day=date.fromisoformat(r["day"]),
               events=r["events"] or 0) for r in rows if r["ok"] and r["events"] is not None]
    return ok, len(rows) - len(ok)


def draw(job_id: str, run_id: str, units: Iterable[Unit], not_examined: int, candidates: "Iterable[Candidate]",
         cfg: ExplorationConfig) -> ExplorationSample:
    """Pure: the recorded, reproducible sample of ordinary-looking units (see the module docstring)."""
    flagged: dict[str, list[Interval]] = defaultdict(list)
    for c in candidates:
        flagged[c.subject_ref].append(c.period)
    in_candidate = below = 0
    pool: dict[str, list[Unit]] = defaultdict(list)
    for u in sorted(set(units), key=lambda u: (u.subject_ref, u.source_id, u.day)):
        start = _start(u.day)
        if any(p.start < start + timedelta(days=1) and start < p.end for p in flagged[u.subject_ref]):
            in_candidate += 1
        elif u.events < cfg.min_events:
            below += 1
        else:
            pool[_stratum(u, cfg.strata)].append(u)
    seed, seed_source = (cfg.seed, "config") if cfg.seed is not None else (derived_seed(run_id), "run_id")
    queues = {}
    for name in sorted(pool):
        items = list(pool[name])
        random.Random(f"{seed}|{name}").shuffle(items)
        queues[name] = items
    taken: dict[str, int] = defaultdict(int)
    picked: list[tuple[str, Unit]] = []
    while len(picked) < cfg.max_windows and any(taken[n] < len(q) for n, q in queues.items()):
        for name, q in queues.items():
            if len(picked) < cfg.max_windows and taken[name] < len(q):
                picked.append((name, q[taken[name]]))
                taken[name] += 1
    windows = tuple(ExplorationWindow(window_id=window_id(job_id, u), subject_ref=u.subject_ref, source_id=u.source_id,
                                      period=Interval(start=_start(u.day), end=_start(u.day) + timedelta(days=1)),
                                      stratum=name, events=u.events) for name, u in picked)
    return ExplorationSample(
        job_id=job_id, method=METHOD, seed=seed, seed_source=seed_source, config=cfg,
        eligible=sum(len(q) for q in queues.values()), excluded_candidate=in_candidate,
        excluded_not_examined=not_examined, excluded_below_min_events=below,
        strata=tuple(StratumCount(stratum=n, eligible=len(q), sampled=taken[n]) for n, q in queues.items()),
        windows=windows)
