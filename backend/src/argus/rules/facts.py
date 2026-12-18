"""Rule facts from a completed run's stored, unexpired outputs (never records, never a re-read of the source).

    inputs = job_facts(conn, job_id, discovery_config)   # JobFacts: facts, available kinds, examined days

Available per job:
- deviation, change_point: the 06A/06B analytics rows, when the job's analytics status is `stored`;
- candidate: 08A candidates ranked from those rows, when a discovery configuration is approved;
- aigov: evidence of the job's stored 12B review, when one exists;
- correlation_link: links of the job's stored 09A expansions (only the anchors analysts expanded), when any exist.
Command facts are never stored (11B reads commands live), so `command` is unavailable for replay and shadow:
a rule reading an unavailable kind gets no counts for that job (unknown, not zero).

Examined days: UTC days with at least one deviation row that is not `excluded_gap`. They are the denominators
of replay forecasts; days outside them are unknown.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from argus.db import now_utc, ts

from .evaluate import RuleFact


@dataclass
class JobFacts:
    job_id: str
    state: str  # available, or the analytics state (not_run, expired, failed, config_unset ...)
    facts: list[RuleFact] = field(default_factory=list)
    kinds: frozenset[str] = frozenset()
    examined_days: frozenset[date] = frozenset()


def _live(conn: sqlite3.Connection, sql: str, job_id: str) -> list[sqlite3.Row]:
    return conn.execute(f"{sql} WHERE job_id = ? AND (expires_at IS NULL OR expires_at > ?)",
                        (job_id, ts(now_utc()))).fetchall()


def _analytics_state(conn: sqlite3.Connection, job_id: str) -> str:
    from argus.analytics.store import load

    run = load(conn, job_id)
    return "not_run" if run is None else "available" if run.status == "stored" else run.status


def _deviation_facts(conn: sqlite3.Connection, job_id: str) -> tuple[list[RuleFact], set[date]]:
    from argus.analytics import Deviation

    facts, examined = [], set()
    for (raw,) in _live(conn, "SELECT record_json FROM analytics_deviations", job_id):
        d = Deviation.model_validate_json(raw)
        day = d.period.start.date()
        if d.label.value != "excluded_gap":
            examined.add(day)
        source = d.source_ids[0] if d.source_ids else None
        facts.append(RuleFact(
            kind="deviation", subject_ref=d.subject_ref, day=day,
            attrs={"source": source, "feature": d.feature.value, "key": d.key, "label": d.label.value,
                   "robust_z": d.robust_z, "abs_change": d.abs_change, "value": d.value,
                   "hint": d.classification_hint.value if d.classification_hint else None},
            refs=(f"deviation:{source}:{d.feature.value}:{d.key or '-'}:{day.isoformat()}",)))
    return facts, examined


def _change_facts(conn: sqlite3.Connection, job_id: str) -> list[RuleFact]:
    from argus.analytics.records import ChangePoint

    out = []
    for (raw,) in _live(conn, "SELECT record_json FROM analytics_changes", job_id):
        c = ChangePoint.model_validate_json(raw)
        out.append(RuleFact(
            kind="change_point", subject_ref=c.subject_ref, day=c.day,
            attrs={"source": c.source_id, "feature": c.feature.value, "key": c.key,
                   "hint": c.classification_hint.value, "effect": c.effect, "abs_change": c.abs_change,
                   "gap_days_between": float(c.gap_days_between)},
            refs=(f"change:{c.source_id}:{c.feature.value}:{c.key or '-'}:{c.day.isoformat()}",)))
    return out


def _candidate_facts(conn: sqlite3.Connection, job_id: str, cfg) -> list[RuleFact]:
    from argus.discovery.background import load_candidates

    state, candidates = load_candidates(conn, job_id, cfg)
    return [RuleFact(
        kind="candidate", subject_ref=c.subject_ref, day=c.period.start.date(),
        attrs={"basis": c.basis, "isolated": c.isolated, "robust_z": c.magnitude.robust_z,
               "deviating_days": float(c.persistence.deviating_days), "span_days": float(c.persistence.span_days),
               "longest_run_days": float(c.persistence.longest_run_days),
               "independent_sources": float(c.corroboration.independent_sources),
               "change_points": float(c.corroboration.change_points), "coverage": c.coverage.state},
        refs=(c.candidate_id,)) for c in candidates] if state == "available" else []


def _aigov_facts(conn: sqlite3.Connection, job_id: str) -> list[RuleFact] | None:
    from argus.aigov.review import AIEvidence

    row = conn.execute("SELECT record_json FROM aigov_reviews WHERE job_id = ? AND "
                       "(expires_at IS NULL OR expires_at > ?)", (job_id, ts(now_utc()))).fetchone()
    if row is None:
        return None
    out = []
    for raw in json.loads(row[0])["review"]["evidence"]:
        e = AIEvidence.model_validate(raw)
        seen = e.first_seen or (e.effective.start if e.effective else None)
        if e.subject_id is None or seen is None:
            continue  # unresolved identity or undated evidence cannot be placed on a subject-day
        out.append(RuleFact(
            kind="aigov", subject_ref=e.subject_id, day=seen.date(),
            attrs={"state": e.state, "match_strength": e.match_strength, "category": e.category,
                   "hash_conflict": e.hash_conflict},
            refs=tuple(f"{r.source_id}/{r.raw_locator or r.source_event_id}" for r in e.provenance.refs[:3])))
    return out


def _correlation_facts(conn: sqlite3.Connection, job_id: str) -> list[RuleFact] | None:
    from argus.correlation import Correlation

    rows = _live(conn, "SELECT record_json FROM correlation_summaries", job_id)
    if not rows:
        return None
    out, seen = [], set()
    for (raw,) in rows:
        corr = Correlation.model_validate_json(raw)
        for chain in corr.chains:
            obs = {o.obs_id: o for o in chain.observations}
            for link in chain.links:
                later = obs.get(link.later)
                if later is None or later.subject_id is None or link.link_id in seen:
                    continue
                seen.add(link.link_id)
                out.append(RuleFact(
                    kind="correlation_link", subject_ref=later.subject_id, day=later.at.date(),
                    attrs={"strength": link.strength, "order": link.order, "window": link.window,
                           "independent": link.independent, "key_rules": tuple(k.rule for k in link.keys)},
                    refs=(f"link:{link.link_id}",)))
    return out


def job_facts(conn: sqlite3.Connection, job_id: str, discovery_config=None) -> JobFacts:
    state = _analytics_state(conn, job_id)
    if state != "available":
        return JobFacts(job_id, state)
    facts, examined = _deviation_facts(conn, job_id)
    facts += _change_facts(conn, job_id)
    kinds = {"deviation", "change_point"}
    if discovery_config is not None:
        try:
            facts += _candidate_facts(conn, job_id, discovery_config)
            kinds.add("candidate")
        except ImportError:
            pass
    for kind, loader in (("aigov", _aigov_facts), ("correlation_link", _correlation_facts)):
        try:
            extra = loader(conn, job_id)
        except (ImportError, sqlite3.OperationalError):
            extra = None  # module absent or its table not present
        if extra is not None:
            facts += extra
            kinds.add(kind)
    return JobFacts(job_id, "available", facts, frozenset(kinds), frozenset(examined))
