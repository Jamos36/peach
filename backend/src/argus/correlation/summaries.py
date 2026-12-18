"""Temporary hierarchical summaries (09B): session, daily and monthly summaries of one approved subject of a run,
with links back to the source windows (and, for sessions, the events) they come from.

    data = load_subject(conn, job_id, plan, subject, refs, discovery_cfg)      # windows, analytics, candidates
    days = daily(job_id, plan, subject, data, period, avail)                    # one Summary per UTC day
    months = monthly(job_id, plan, subject, data, period, avail, days)          # roll-up of those days
    sess = sessions(job_id, plan, subject, events, reads, data, avail, gap)     # live reads, bursts by gap

Rules:
- Counts are measured or unknown, never estimated. A period's events are known only when the subject's committed
  windows of every source lie inside the period, were all examined and tile it with no uncommitted day; otherwise
  null with the reason per source. Monthly and window roll-ups add their children's action, family, label and
  flag counts; their event totals are computed from the windows the same way as a day's.
- Every summary lists its source windows (source, start, end, coverage state) and whether each can still be read
  back: `source_expired` (before the source's retention floor), `source_removed`, `source_module_unavailable`,
  `source_disconnected` (04D), `scope_expired` / `scope_denied:<code>` (approved scope no longer holds),
  `not_committed`. A session whose source read failed carries `source_read_failed:<code>`.
- Content is never summarized: counts, dates, source ids, coverage codes, analytics labels, approved command
  families and event references. Action keys (session counts, daily `action_rate` counts and flag keys) are
  categorical only: `argus.inference.redact.category` keeps a short vocabulary-like action name and folds
  anything else (credentials, identifiers, paths, free text, opaque tokens) into `other` (20C-D2).
- Summaries are temporary: stored job-scoped (migration 0018) only to be retained or re-read, deleted with the
  job's checkpoints (retention purge, job deletion) and whenever a new attempt of the job starts (its scratch is
  recreated). `retain` copies one daily, monthly or window summary into the case's retained evidence with a
  SHA-256 over its canonical JSON, the analyst and the reason; that copy alone outlives the job's temporary data.
  Session summaries are built from records read live and are never retained (`SessionNotRetainable`): keeping
  anything of those records goes through two-step excerpt preservation (D-015).
- Subjects are the run's approved subjects only (`check_subjects`); nothing here can add one.
"""

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import NonNegativeInt, PositiveFloat, PositiveInt

from argus.contracts import Contract, EventRef, Interval, NormalizedEvent, RunPlan, UtcDatetime
from argus.db import now_utc, retention_expiry, ts
from argus.inference.redact import OTHER, category
from argus.inference.service import Limits

from .model import SourceRead

Level = Literal["session", "daily", "monthly", "window"]
DAY = timedelta(days=1)
_TICK = timedelta(microseconds=1)
STATEMENT = ("Machine summary: measured counts, coverage codes, analytics labels and references to source windows "
             "and events only, never record content. Unknown counts are null, never zero. It describes recorded "
             "activity; it does not judge it.")
RETAINED_KIND = "summary/1"


class SubjectOutOfRun(Exception):
    """A request named subjects that are not subjects of the approved run. Nothing is read for them."""

    code = "scope_expansion_refused"

    def __init__(self, refused: Sequence[str]):
        super().__init__(self.code)
        self.refused = tuple(refused)


def check_subjects(plan: RunPlan, subjects: Iterable[str]) -> tuple[str, ...]:
    """The requested subjects when every one is a subject of the frozen run; raises SubjectOutOfRun otherwise."""
    asked = tuple(dict.fromkeys(subjects))
    if refused := [s for s in asked if s not in plan.subject_ids]:
        raise SubjectOutOfRun(refused)
    return asked


class NarrativeLimits(Contract):
    model: Limits
    scope_violations: NonNegativeInt  # refused subject requests tolerated; one more stops the narrative


class SummaryConfig(Contract):
    """Site configuration for live session summaries and the optional narrative (P-007: no defaults; tests set
    explicit values)."""

    session_gap_seconds: PositiveFloat  # a pause longer than this between two events starts a new session
    max_span_seconds: PositiveInt  # longest period one session listing reads live
    max_events: PositiveInt  # events read per listing, split evenly across the run's sources
    source_timeout_seconds: PositiveFloat
    narrative: NarrativeLimits | None = None  # None: no model narrative offered


# Contracts ---------------------------------------------------------------------------------------------------

class WindowLink(Contract):
    """One source window behind a summary: the run's committed window (coverage of this subject) or a UTC day no
    committed window of the source touches."""

    source_id: str
    start: UtcDatetime
    end: UtcDatetime
    state: str  # CoverageState value, no_subject_detail, or not_committed
    events: NonNegativeInt | None = None  # examined windows only
    reason: str | None = None  # coverage reason code
    available: bool  # the window can still be read back at its source within the approved scope
    unavailable_reason: str | None = None


class Marker(Contract):
    source_id: str | None  # None: the whole run (scope)
    reason: str


class SourceCount(Contract):
    source_id: str
    events: NonNegativeInt | None  # None: unknown for this period (reason)
    reason: str | None = None  # not_committed | window_spans_period | no_subject_detail | <state>[:<reason>]
    windows: NonNegativeInt  # committed windows overlapping the period
    windows_examined: NonNegativeInt


class Tally(Contract):
    key: str
    count: NonNegativeInt


class Flag(Contract):
    kind: Literal["deviation", "change_point", "candidate"]
    ref: str | None = None  # change id or candidate id
    source_id: str | None = None
    day: date
    feature: str | None = None
    key: str | None = None
    label: str | None = None  # deviation label or change-point hint
    robust_z: float | None = None
    abs_change: float | None = None


class Summary(Contract):
    summary_id: str
    job_id: str
    run_id: str
    level: Level
    subject_ref: str  # approved subject id of the run
    period: Interval
    events: NonNegativeInt | None  # measured; None unless every source is known for the whole period
    events_read: NonNegativeInt | None = None  # sessions: events read live (all of them only when complete)
    complete: bool
    sources: tuple[SourceCount, ...]
    actions: tuple[Tally, ...] = ()  # events per action (analytics daily values of covered days; sessions: read)
    command_families: tuple[Tally, ...] = ()  # analytics daily values of covered days
    deviation_labels: tuple[Tally, ...] = ()  # stored analytics records by label
    flags: tuple[Flag, ...] = ()
    windows: tuple[WindowLink, ...]
    unavailable: tuple[Marker, ...] = ()
    event_refs: tuple[EventRef, ...] = ()  # sessions only
    children: tuple[str, ...] = ()  # summary ids rolled up into this one
    truncated: bool = False  # sessions: a source read stopped at its bound
    statement: str = STATEMENT
    computed_at: UtcDatetime


def summary_id(job_id: str, level: str, subject: str, period: Interval) -> str:
    raw = f"{job_id}|{level}|{subject}|{ts(period.start)}|{ts(period.end)}"
    return "sum-" + hashlib.sha256(raw.encode()).hexdigest()[:20]


def change_id(source_id: str, subject_ref: str, feature: str, key: str | None, day: date) -> str:
    """Stable id of a stored change point (analytics change points carry none)."""
    raw = f"{source_id}|{subject_ref}|{feature}|{key or ''}|{day.isoformat()}"
    return "chg-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


# Loading -----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowRow:
    source_id: str
    start: datetime
    end: datetime
    state: str
    events: int | None
    reason: str | None


@dataclass
class SubjectData:
    """Everything stored for one subject of a job: committed windows (per source, with this subject's coverage)
    and job-scoped analytics, change points and candidates."""

    windows: list[WindowRow]
    touched: dict[str, set[date]]  # source -> UTC days any committed window of the source touches
    deviations: list  # argus.analytics.Deviation
    changes: list  # (change id, argus.analytics.ChangePoint)
    candidates: list  # argus.discovery.Candidate
    min_robust_z: float | None = None  # deviation flags (discovery configuration); None: no deviation flags

    def __post_init__(self) -> None:  # day indexes: long runs have thousands of days and windows
        self._windows: dict[date, list[WindowRow]] = defaultdict(list)
        for w in self.windows:
            for d in _days(w.start, w.end):
                self._windows[d].append(w)
        self._deviations: dict[date, list] = defaultdict(list)
        for dev in self.deviations:
            self._deviations[dev.period.start.date()].append(dev)

    def overlapping(self, period: Interval) -> list[WindowRow]:
        found = {id(w): w for d in _days(period.start, period.end) for w in self._windows.get(d, ())
                 if w.start < period.end and period.start < w.end}
        return sorted(found.values(), key=lambda w: (w.source_id, w.start))

    def deviations_on(self, day: date) -> list:
        return self._deviations.get(day, [])


def _dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw).astimezone(UTC)


def _days(lo: datetime, hi: datetime) -> list[date]:
    d, out = lo.date(), []
    while datetime.combine(d, time(), UTC) < hi:
        out.append(d)
        d += DAY
    return out


def load_subject(conn: sqlite3.Connection, job_id: str, plan: RunPlan, subject: str,
                 refs: Mapping[str, tuple[str, ...]], discovery_cfg=None) -> SubjectData:
    """`refs`: source id -> the subject's references at that source (direct identity: the subject id itself)."""
    now = ts(now_utc())
    windows, touched = [], {s: set() for s in plan.source_ids}
    rows = conn.execute("SELECT source_id, window_start, window_end, meta_json FROM checkpoints WHERE job_id = ? AND "
                        "(expires_at IS NULL OR expires_at > ?) ORDER BY source_id, window_start", (job_id, now))
    detail = {}
    for r in conn.execute("SELECT source_id, window_start, subject_ref, state, events, reason FROM checkpoint_subjects "
                          "WHERE job_id = ?", (job_id,)):
        if r["subject_ref"] in refs.get(r["source_id"], ()):
            detail.setdefault((r["source_id"], r["window_start"]), []).append(r)
    for r in rows:
        lo, hi = _dt(r["window_start"]), _dt(r["window_end"])
        touched.setdefault(r["source_id"], set()).update(_days(lo, hi))
        meta = json.loads(r["meta_json"] or "{}")
        subj = detail.get((r["source_id"], r["window_start"]))
        if not subj:
            state, events, reason = "no_subject_detail", None, None
        else:
            examined = all(s["state"] == "examined" for s in subj)
            state = "examined" if examined else next(s["state"] for s in subj if s["state"] != "examined")
            reason = next((s["reason"] for s in subj if s["state"] != "examined"), None)
            events = sum(s["events"] or 0 for s in subj) if examined else None
        if meta.get("before_retention"):
            reason = "before_retention"
        windows.append(WindowRow(r["source_id"], lo, hi, state, events, reason))
    all_refs = {r for rs in refs.values() for r in rs}
    deviations, changes, candidates, min_z = [], [], [], None
    if all_refs:
        from argus.analytics import ChangePoint, Deviation
        marks = ", ".join("?" * len(all_refs))
        deviations = [Deviation.model_validate_json(raw) for (raw,) in conn.execute(
            f"SELECT record_json FROM analytics_deviations WHERE job_id = ? AND subject_ref IN ({marks}) AND "
            "(expires_at IS NULL OR expires_at > ?) ORDER BY day, source_id, feature, key", (job_id, *all_refs, now))]
        for (raw,) in conn.execute(
                f"SELECT record_json FROM analytics_changes WHERE job_id = ? AND subject_ref IN ({marks}) AND "
                "(expires_at IS NULL OR expires_at > ?) ORDER BY day, source_id, feature, key", (job_id, *all_refs, now)):
            p = ChangePoint.model_validate_json(raw)
            changes.append((change_id(p.source_id, p.subject_ref, p.feature.value, p.key, p.day), p))
    if discovery_cfg is not None:
        from argus.discovery.background import load_candidates
        _, items = load_candidates(conn, job_id, discovery_cfg)
        candidates = [c for c in items if c.subject_ref in all_refs or c.subject_ref == subject]
        min_z = discovery_cfg.min_robust_z
    return SubjectData(windows, touched, deviations, changes, candidates, min_z)


def availability(conn: sqlite3.Connection, plan: RunPlan, case_id: str, module_status: Mapping[str, str]
                 ) -> dict[str, str | None]:
    """Per source of the run: None when its windows can still be read back, else the reason. `module_status`:
    module id -> status value (registry)."""
    from argus.cases.scopes import ScopeDenied
    from argus.db import list_sources
    from argus.db.source_status import load_contacts
    from argus.jobs.binding import check_plan_scope

    configured = {c.id: c for c in list_sources(conn)}
    contacts = load_contacts(conn)
    out: dict[str, str | None] = {}
    for source_id in plan.source_ids:
        try:
            check_plan_scope(conn, plan, case_id, source_id)
        except ScopeDenied as e:
            out[source_id] = e.code if e.code == "scope_expired" else f"scope_denied:{e.code}"
            continue
        cfg = configured.get(source_id)
        if cfg is None:
            out[source_id] = "source_removed"
        elif module_status.get(cfg.kind) != "available":
            out[source_id] = "source_module_unavailable"
        elif (c := contacts.get(source_id)) is not None and c.state == "disconnected":
            out[source_id] = "source_disconnected"
        else:
            out[source_id] = None
    return out


# Building ----------------------------------------------------------------------------------------------------

def clip(period: Interval, plan: RunPlan) -> Interval | None:
    lo, hi = max(period.start, plan.interval.start), min(period.end, plan.interval.end)
    return Interval(start=lo, end=hi) if lo < hi else None


def _link(w: WindowRow, avail: Mapping[str, str | None]) -> WindowLink:
    why = "source_expired" if w.reason == "before_retention" else avail.get(w.source_id, "source_removed")
    return WindowLink(source_id=w.source_id, start=w.start, end=w.end, state=w.state, events=w.events,
                      reason=w.reason, available=why is None, unavailable_reason=why)


def _links(data: SubjectData, period: Interval, avail: Mapping[str, str | None]) -> list[WindowLink]:
    out = [_link(w, avail) for w in data.overlapping(period)]
    for source_id, days in data.touched.items():
        for d in _days(period.start, period.end):
            if d not in days:
                start = datetime.combine(d, time(), UTC)
                out.append(WindowLink(source_id=source_id, start=max(start, period.start),
                                      end=min(start + DAY, period.end), state="not_committed", available=False,
                                      unavailable_reason="not_committed"))
    return sorted(out, key=lambda w: (w.source_id, w.start))


def _source_counts(data: SubjectData, period: Interval) -> list[SourceCount]:
    out = []
    inside = data.overlapping(period)
    for source_id in sorted(data.touched):
        ws = [w for w in inside if w.source_id == source_id]
        examined = [w for w in ws if w.state == "examined" and w.events is not None]
        covered = sum(((min(w.end, period.end) - max(w.start, period.start)) for w in ws), timedelta())
        reason = None
        if any(w.start < period.start or w.end > period.end for w in ws):
            reason = "window_spans_period"
        elif bad := next((w for w in ws if w not in examined), None):
            reason = bad.state + (f":{bad.reason}" if bad.reason else "")
        elif covered < period.end - period.start:
            reason = "not_committed"
        out.append(SourceCount(source_id=source_id, events=sum(w.events for w in examined) if reason is None else None,
                               reason=reason, windows=len(ws), windows_examined=len(examined)))
    return out


def _markers(links: Iterable[WindowLink], extra: Iterable[Marker] = ()) -> tuple[Marker, ...]:
    found = {(w.source_id, w.unavailable_reason) for w in links if w.unavailable_reason not in (None, "not_committed")}
    found |= {(m.source_id, m.reason) for m in extra}
    return tuple(Marker(source_id=s, reason=r) for s, r in sorted(found, key=lambda x: (x[0] or "", x[1])))


def action_key(value: str | None) -> str | None:
    """The categorical key an action value is counted under (`other` unless it is a plain vocabulary token)."""
    return category(value)


def _flag_key(feature: str, key: str | None) -> str | None:
    return action_key(key) if feature == "action_rate" else key


def _tallies(c: Counter) -> tuple[Tally, ...]:
    return tuple(Tally(key=k, count=n) for k, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def _flags(data: SubjectData, day: date) -> list[Flag]:
    out = []
    for d in data.deviations_on(day):
        if (data.min_robust_z is not None and d.robust_z is not None
                and abs(d.robust_z) >= data.min_robust_z):
            out.append(Flag(kind="deviation", source_id=d.source_ids[0], day=day, feature=d.feature.value,
                            key=_flag_key(d.feature.value, d.key),
                            label=d.label.value, robust_z=d.robust_z, abs_change=d.abs_change))
    for cid, p in data.changes:
        if p.day == day:
            out.append(Flag(kind="change_point", ref=cid, source_id=p.source_id, day=day, feature=p.feature.value,
                            key=_flag_key(p.feature.value, p.key), label=p.classification_hint.value,
                            abs_change=p.abs_change))
    start = datetime.combine(day, time(), UTC)
    for c in data.candidates:
        if c.period.start < start + DAY and start < c.period.end:
            out.append(Flag(kind="candidate", ref=c.candidate_id, day=c.period.start.date(),
                            robust_z=c.magnitude.robust_z))
    return out


def _summary(job_id: str, plan: RunPlan, subject: str, level: Level, period: Interval, data: SubjectData,
             avail: Mapping[str, str | None], **kw) -> Summary:
    counts = _source_counts(data, period)
    links = _links(data, period, avail)
    known = bool(counts) and all(c.events is not None for c in counts)
    return Summary(summary_id=summary_id(job_id, level, subject, period), job_id=job_id, run_id=plan.run_id,
                   level=level, subject_ref=subject, period=period,
                   events=sum(c.events for c in counts) if known else None, complete=known, sources=tuple(counts),
                   windows=tuple(links), unavailable=_markers(links), computed_at=now_utc(), **kw)


def daily(job_id: str, plan: RunPlan, subject: str, data: SubjectData, period: Interval,
          avail: Mapping[str, str | None]) -> list[Summary]:
    """One summary per UTC day of `period` (already inside the run interval)."""
    out = []
    for d in _days(period.start, period.end):
        start = datetime.combine(d, time(), UTC)
        day = Interval(start=max(start, period.start), end=min(start + DAY, period.end))
        actions, families, labels = Counter(), Counter(), Counter()
        for dev in data.deviations_on(d):
            labels[dev.label.value] += 1
            if dev.numerator is not None and dev.key is not None:
                if dev.feature.value == "action_rate":
                    actions[action_key(dev.key) or OTHER] += dev.numerator
                elif dev.feature.value == "command_family_events":
                    families[dev.key] += dev.numerator
        out.append(_summary(job_id, plan, subject, "daily", day, data, avail, actions=_tallies(actions),
                            command_families=_tallies(families), deviation_labels=_tallies(labels),
                            flags=tuple(_flags(data, d))))
    return out


def rollup(job_id: str, plan: RunPlan, subject: str, level: Level, period: Interval, data: SubjectData,
           avail: Mapping[str, str | None], children: Sequence[Summary]) -> Summary:
    """A summary of `period` whose counts add up its child summaries (inside the period) and whose event total is
    computed from the windows like a day's."""
    inside = [c for c in children if period.start <= c.period.start and c.period.end <= period.end]
    sums = {f: Counter() for f in ("actions", "command_families", "deviation_labels")}
    for c in inside:
        for f, counter in sums.items():
            for t in getattr(c, f):
                counter[t.key] += t.count
    flags = list(dict.fromkeys(f for c in inside for f in c.flags))
    return _summary(job_id, plan, subject, level, period, data, avail, actions=_tallies(sums["actions"]),
                    command_families=_tallies(sums["command_families"]),
                    deviation_labels=_tallies(sums["deviation_labels"]), flags=tuple(flags),
                    children=tuple(c.summary_id for c in inside))


def months(period: Interval) -> list[Interval]:
    out, d = [], period.start
    while d < period.end:
        first = datetime.combine(date(d.year, d.month, 1), time(), UTC)
        nxt = datetime.combine(date(d.year + d.month // 12, d.month % 12 + 1, 1), time(), UTC)
        out.append(Interval(start=max(first, period.start), end=min(nxt, period.end)))
        d = nxt
    return out


def monthly(job_id: str, plan: RunPlan, subject: str, data: SubjectData, period: Interval,
            avail: Mapping[str, str | None], days: Sequence[Summary] | None = None) -> list[Summary]:
    days = list(days) if days is not None else daily(job_id, plan, subject, data, period, avail)
    return [rollup(job_id, plan, subject, "monthly", m, data, avail, days) for m in months(period)]


def sessions(job_id: str, plan: RunPlan, subject: str, events: Sequence[NormalizedEvent],
             reads: Sequence[SourceRead], data: SubjectData, avail: Mapping[str, str | None],
             gap_seconds: float) -> list[Summary]:
    """Bursts of the subject's events (already filtered to the subject and the read window) separated by more
    than `gap_seconds`. Counts are of the events read; `events` is set only when every source read completely."""
    complete = bool(reads) and all(r.state == "complete" for r in reads)
    failed = [Marker(source_id=r.source_id, reason=f"source_read_failed:{r.reason or 'unknown'}")
              for r in reads if r.state == "unavailable"]
    ordered = sorted(events, key=lambda e: (e.timestamp, e.source_id, e.source_event_id or "", e.raw_locator or ""))
    groups: list[list[NormalizedEvent]] = []
    for e in ordered:
        if groups and (e.timestamp - groups[-1][-1].timestamp).total_seconds() <= gap_seconds:
            groups[-1].append(e)
        else:
            groups.append([e])
    out = []
    for g in groups:
        period = Interval(start=g[0].timestamp, end=g[-1].timestamp + _TICK)
        links = _links(data, period, avail)
        per_source = Counter(e.source_id for e in g)
        out.append(Summary(
            summary_id=summary_id(job_id, "session", subject, period), job_id=job_id, run_id=plan.run_id,
            level="session", subject_ref=subject, period=period, events=len(g) if complete else None,
            events_read=len(g), complete=complete,
            sources=tuple(SourceCount(source_id=s, events=per_source.get(s, 0) if complete else None,
                                      reason=None if complete else "read_incomplete",
                                      windows=sum(1 for w in links if w.source_id == s and w.state != "not_committed"),
                                      windows_examined=sum(1 for w in links if w.source_id == s
                                                           and w.state == "examined"))
                          for s in sorted(plan.source_ids)),
            actions=_tallies(Counter(k for e in g if (k := action_key(e.action)) is not None)), windows=tuple(links),
            unavailable=_markers(links, failed),
            event_refs=tuple(EventRef(source_id=e.source_id, source_event_id=e.source_event_id,
                                      raw_locator=e.raw_locator) for e in g),
            truncated=any(r.state == "truncated" for r in reads), computed_at=now_utc()))
    return out


def with_availability(s: Summary, avail: Mapping[str, str | None]) -> Summary:
    """A stored summary with its window availability re-evaluated now (scope, source status)."""
    links = tuple(w if w.state == "not_committed" else w.model_copy(update={
        "available": (why := "source_expired" if w.reason == "before_retention" else avail.get(w.source_id,
                                                                                            "source_removed")) is None,
        "unavailable_reason": why}) for w in s.windows)
    kept = [m for m in s.unavailable if m.reason.startswith("source_read_failed:")]
    return s.model_copy(update={"windows": links, "unavailable": _markers(links, kept)})


# Temporary storage and retention -----------------------------------------------------------------------------

def save(conn: sqlite3.Connection, items: Iterable[Summary]) -> None:
    expires = retention_expiry(conn, "checkpoints")
    conn.executemany(
        "INSERT INTO summaries (job_id, summary_id, level, subject_ref, period_start, period_end, record_json, "
        "computed_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id, summary_id) DO UPDATE SET "
        "record_json = excluded.record_json, computed_at = excluded.computed_at, expires_at = excluded.expires_at",
        [(s.job_id, s.summary_id, s.level, s.subject_ref, ts(s.period.start), ts(s.period.end), s.model_dump_json(),
          ts(s.computed_at), expires) for s in items])


def load(conn: sqlite3.Connection, job_id: str, sid: str) -> Summary | None:
    row = conn.execute("SELECT record_json FROM summaries WHERE job_id = ? AND summary_id = ? AND "
                       "(expires_at IS NULL OR expires_at > ?)", (job_id, sid, ts(now_utc()))).fetchone()
    return Summary.model_validate_json(row[0]) if row else None


class SessionNotRetainable(Exception):
    """Session summaries come from records read live; they are not retained as evidence (D-015: record content is
    kept only through two-step excerpt preservation)."""

    code = "session_not_retainable"


RETAINABLE: frozenset[str] = frozenset({"daily", "monthly", "window"})


class RetainedSummary(Contract):
    """retained_evidence.ref_json of a retained summary: exactly the bytes its sha256 covers."""

    kind: Literal["summary/1"] = RETAINED_KIND
    job_id: str
    run_id: str
    summary: Summary


class RetainedView(Contract):
    evidence_id: str
    case_id: str
    job_id: str
    summary_id: str
    sha256: str  # over the canonical JSON of the RetainedSummary (sorted keys, compact separators)
    retained_by: str
    reason: str
    retained_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    created: bool  # false: this exact summary was already retained in the case


def canonical(r: RetainedSummary) -> str:
    return json.dumps(r.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def retain(conn: sqlite3.Connection, case_id: str, s: Summary, user_id: str, reason: str,
           retention_days: int | None) -> RetainedView:
    """Copy one daily, monthly or window summary into the case's retained evidence (idempotent per case and
    content). Session summaries raise SessionNotRetainable."""
    if s.level not in RETAINABLE:
        raise SessionNotRetainable(s.level)
    body = RetainedSummary(job_id=s.job_id, run_id=s.run_id, summary=s)
    text = canonical(body)
    digest = hashlib.sha256(text.encode()).hexdigest()
    eid = "ret-" + hashlib.sha256(f"{case_id}|{digest}".encode()).hexdigest()[:20]
    row = conn.execute("SELECT * FROM retained_evidence WHERE id = ?", (eid,)).fetchone()
    created = row is None
    if created:
        now = now_utc()
        expires = ts(now + timedelta(days=retention_days)) if retention_days else retention_expiry(
            conn, "retained_evidence", now)
        conn.execute("INSERT INTO retained_evidence (id, case_id, ref_json, retained_by, reason, retained_at, "
                     "expires_at, sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (eid, case_id, text, user_id, reason, ts(now), expires, digest))
        row = conn.execute("SELECT * FROM retained_evidence WHERE id = ?", (eid,)).fetchone()
    return RetainedView(evidence_id=eid, case_id=case_id, job_id=s.job_id, summary_id=s.summary_id,
                        sha256=row["sha256"], retained_by=row["retained_by"], reason=row["reason"],
                        retained_at=row["retained_at"], expires_at=row["expires_at"], created=created)
