"""Sequence mining (08B): ordered action n-grams per subject within covered days, rare relative to the subject's
own mined history. Pure Polars/Python; nothing about record content is kept beyond action tokens, support counts,
days and a few event references per rare sequence.

    result = mine(frame, days, cfg)                              # pure, tested on inline rows
    run = await mine_job(conn, plan, scope, job_id, days, cfg)   # live, bounded retrieval of selected days

Tokens are the normalized `action` of each event (null -> "(none)"). Per subject, events are ordered by time (then
source and event id), cut into sessions at day boundaries and at gaps longer than `max_gap_seconds`, and every
contiguous n-gram (n_min..n_max) of a session is counted. Support is the number of the subject's mined days that
contain the n-gram. A subject with fewer than `min_history_days` mined days has limited history: its n-grams are
counted but none is called rare. Rare: support <= rare_max_support. Rarity is about the subject's own covered
history only, never a population and never a verdict.

Day selection for a live run (`select_days`): the eligible days are the run's UTC days with examined events. All
are mined when they fit `max_days`; otherwise candidate days first, then exploration days, then a seeded sample of
the rest (recorded as sampled, with the seed). A day whose retrieval was truncated or unavailable is not mined
(skipped with its reason), so support never counts a partial day.
"""

import hashlib
import random
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

import polars as pl
from pydantic import Field, PositiveFloat, PositiveInt, model_validator

from argus.contracts import Contract, EventRef, Interval, RunPlan
from argus.inference.scoped import EvidenceScope

NONE_TOKEN = "(none)"
SELECTION_METHOD = "candidates_then_exploration_then_seeded/1"


class SequenceConfig(Contract):
    """Site configuration (P-007: no defaults)."""

    n_min: int = Field(ge=2, le=5)
    n_max: int = Field(ge=2, le=5)
    max_gap_seconds: PositiveFloat  # a longer pause starts a new session
    rare_max_support: PositiveInt  # rare: seen on at most this many of the subject's mined days
    min_history_days: PositiveInt  # fewer mined days: limited history, nothing called rare
    max_rare: PositiveInt  # rare sequences reported per subject
    refs_per_sequence: PositiveInt  # event references kept per rare sequence (first occurrence)
    max_days: PositiveInt  # days retrieved and mined per run
    max_events_per_day: PositiveInt
    source_timeout_seconds: PositiveFloat
    seed: int | None = None  # day sampling beyond max_days; None: derived from the run id

    @model_validator(mode="after")
    def _ordered(self) -> "SequenceConfig":
        if self.n_min > self.n_max:
            raise ValueError("n_min must not exceed n_max")
        return self


class RareSequence(Contract):
    tokens: tuple[str, ...]
    support_days: int
    occurrences: int
    days: tuple[date, ...]
    refs: tuple[EventRef, ...]


class SubjectSequences(Contract):
    subject_ref: str
    days: int  # mined days (history)
    events: int
    ngrams: int  # n-gram occurrences counted
    distinct: int
    status: Literal["mined", "limited_history"]
    rare: tuple[RareSequence, ...]
    rare_total: int  # before the max_rare bound
    rare_truncated: bool


class DaySelection(Contract):
    eligible: int  # days with examined events (denominator)
    selected: tuple[date, ...]
    sampled: bool  # selection did not take every eligible day
    method: str
    seed: int | None


class DayRead(Contract):
    day: date
    state: Literal["mined", "truncated", "unavailable", "outside_scope"]
    events: int = 0
    reason: str | None = None


class SequenceRun(Contract):
    job_id: str
    config: SequenceConfig
    selection: DaySelection
    reads: tuple[DayRead, ...]
    subjects: tuple[SubjectSequences, ...]
    unresolved_events: int  # events whose subject reference did not resolve to an approved subject (not mined)


# Pure mining -----------------------------------------------------------------------------------------------

def _sessions(f: pl.DataFrame, max_gap: float) -> pl.DataFrame:
    f = f.sort("subject", "ts_utc", "source_id", "source_event_id", nulls_last=True)
    gap = (pl.col("ts_utc").diff().dt.total_microseconds() / 1e6).over("subject", "day")
    new = gap.is_null() | (gap > max_gap)
    return f.with_columns(session=new.cast(pl.Int64).cum_sum().over("subject"))


def mine(frame: pl.DataFrame, days: Mapping[str, Iterable[date]], cfg: SequenceConfig) -> tuple[SubjectSequences, ...]:
    """`frame`: subject, ts_utc, source_id, action, source_event_id, raw_locator (events of the mined days).
    `days`: per subject, the mined days (its history; a day without events still counts)."""
    f = frame.select("subject", "ts_utc", "source_id", "action", "source_event_id", "raw_locator").with_columns(
        token=pl.col("action").fill_null(NONE_TOKEN), day=pl.col("ts_utc").dt.date())
    f = _sessions(f, cfg.max_gap_seconds)
    out = []
    for subject in sorted(set(days) | set(f["subject"].unique().to_list())):
        rows = f.filter(pl.col("subject") == subject)
        history = set(days.get(subject, ())) | set(rows["day"].to_list())
        support: dict[tuple[str, ...], set[date]] = defaultdict(set)
        count: dict[tuple[str, ...], int] = defaultdict(int)
        first: dict[tuple[str, ...], tuple[EventRef, ...]] = {}
        total = 0
        for (_,), s in rows.group_by(["session"], maintain_order=True):
            toks, day = s["token"].to_list(), s["day"][0]
            refs = [EventRef(source_id=a, source_event_id=b, raw_locator=c)
                    for a, b, c in s.select("source_id", "source_event_id", "raw_locator").iter_rows()]
            for n in range(cfg.n_min, cfg.n_max + 1):
                for i in range(len(toks) - n + 1):
                    g = tuple(toks[i:i + n])
                    support[g].add(day)
                    count[g] += 1
                    total += 1
                    first.setdefault(g, tuple(refs[i:i + n][:cfg.refs_per_sequence]))
        limited = len(history) < cfg.min_history_days
        rare = [] if limited else sorted(
            (RareSequence(tokens=g, support_days=len(d), occurrences=count[g], days=tuple(sorted(d)), refs=first[g])
             for g, d in support.items() if len(d) <= cfg.rare_max_support),
            key=lambda r: (r.support_days, r.occurrences, -len(r.tokens), r.tokens))
        out.append(SubjectSequences(subject_ref=subject, days=len(history), events=rows.height, ngrams=total,
                                    distinct=len(support), status="limited_history" if limited else "mined",
                                    rare=tuple(rare[:cfg.max_rare]), rare_total=len(rare),
                                    rare_truncated=len(rare) > cfg.max_rare))
    return tuple(out)


# Live run --------------------------------------------------------------------------------------------------

def eligible_days(conn: sqlite3.Connection, job_id: str) -> list[date]:
    rows = conn.execute("SELECT DISTINCT substr(window_start, 1, 10) FROM checkpoint_subjects WHERE job_id = ? "
                        "AND state = 'examined' AND events > 0 ORDER BY 1", (job_id,))
    return [date.fromisoformat(r[0]) for r in rows]


def select_days(eligible: list[date], first: Iterable[date], run_id: str, cfg: SequenceConfig) -> DaySelection:
    """All eligible days when they fit; else `first` (candidate then exploration days, in order), then a seeded
    sample of the remaining eligible days."""
    if len(eligible) <= cfg.max_days:
        return DaySelection(eligible=len(eligible), selected=tuple(eligible), sampled=False,
                            method="all_eligible", seed=None)
    pool = set(eligible)
    chosen = list(dict.fromkeys(d for d in first if d in pool))[:cfg.max_days]
    seed = cfg.seed if cfg.seed is not None else int.from_bytes(
        hashlib.sha256(f"sequences|{run_id}".encode()).digest()[:8], "big")
    rest = sorted(pool - set(chosen))
    random.Random(seed).shuffle(rest)
    chosen += rest[:cfg.max_days - len(chosen)]
    return DaySelection(eligible=len(eligible), selected=tuple(sorted(chosen)), sampled=True,
                        method=SELECTION_METHOD, seed=seed)


async def mine_job(conn: sqlite3.Connection, plan: RunPlan, scope: EvidenceScope, job_id: str,
                   selection: DaySelection, cfg: SequenceConfig, directory=None) -> SequenceRun:
    """Read each selected day live within the frozen scope (bounded by max_events_per_day), then mine."""
    from argus.correlation.retrieve import clip, resolved_frame, retrieve, subject_map  # 09A scoped retrieval

    subjects = subject_map(conn, plan, directory)
    frames, reads = [], []
    mined: dict[str, set[date]] = defaultdict(set)
    for d in selection.selected:
        start = datetime.combine(d, time(), UTC)
        window, _ = clip(Interval(start=start, end=start + timedelta(days=1)), scope.interval)
        if window is None:
            reads.append(DayRead(day=d, state="outside_scope"))
            continue
        events, sources = await retrieve(scope, window, cfg.max_events_per_day, cfg.source_timeout_seconds)
        if bad := next((s for s in sources if s.state == "unavailable"), None):
            reads.append(DayRead(day=d, state="unavailable", reason=bad.reason))
            continue
        if any(s.state == "truncated" for s in sources):
            reads.append(DayRead(day=d, state="truncated", events=len(events), reason="max_events_per_day"))
            continue
        reads.append(DayRead(day=d, state="mined", events=len(events)))
        for s in scope.subject_ids:
            mined[s].add(d)
        if events:
            frames.append(resolved_frame(events, subjects))
    f = pl.concat(frames) if frames else None
    unresolved = 0
    if f is None:
        f = pl.DataFrame(schema={"subject": pl.String(), "ts_utc": pl.Datetime("us", "UTC"),
                                 "source_id": pl.String(), "action": pl.String(), "source_event_id": pl.String(),
                                 "raw_locator": pl.String()})
    else:
        unresolved = f.filter(pl.col("resolved_subject").is_null()).height
        f = f.filter(pl.col("resolved_subject").is_not_null()).rename({"resolved_subject": "subject"})
    return SequenceRun(job_id=job_id, config=cfg, selection=selection, reads=tuple(reads),
                       subjects=mine(f, mined, cfg), unresolved_events=unresolved)
