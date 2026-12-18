"""Job-scoped correlation summaries (migration 0013), expiring with the job's checkpoints."""

import sqlite3

from argus.contracts import EventRef
from argus.db import now_utc, retention_expiry, ts

from .model import Correlation, Link, Observation, same_record


def save(conn: sqlite3.Connection, job_id: str, key: str, result: Correlation) -> None:
    conn.execute("INSERT INTO correlation_summaries (job_id, summary_key, anchor_kind, record_json, computed_at, "
                 "expires_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (job_id, summary_key) DO UPDATE SET "
                 "record_json = excluded.record_json, computed_at = excluded.computed_at, "
                 "expires_at = excluded.expires_at",
                 (job_id, key, result.anchor.kind, result.model_dump_json(), ts(now_utc()),
                  retention_expiry(conn, "checkpoints")))


def _live(job_id: str) -> tuple[str, list]:
    return "job_id = ? AND (expires_at IS NULL OR expires_at > ?)", [job_id, ts(now_utc())]


def load(conn: sqlite3.Connection, job_id: str, key: str) -> Correlation | None:
    cond, args = _live(job_id)
    row = conn.execute(f"SELECT record_json FROM correlation_summaries WHERE {cond} AND summary_key = ?",
                       [*args, key]).fetchone()
    return Correlation.model_validate_json(row[0]) if row else None


def links_of(conn: sqlite3.Connection, job_id: str, ref: EventRef
             ) -> list[tuple[Link, Observation, Observation]]:
    """Followed links touching `ref` in the job's stored summaries (each distinct pair of observations once)."""
    cond, args = _live(job_id)
    out, seen = [], set()
    for (raw,) in conn.execute(f"SELECT record_json FROM correlation_summaries WHERE {cond} ORDER BY computed_at",
                               args):
        for chain in Correlation.model_validate_json(raw).chains:
            obs = {o.obs_id: o for o in chain.observations}
            for lk in chain.links:
                a, b = obs[lk.earlier], obs[lk.later]
                pair = (a.refs, b.refs)
                if any(same_record(ref, r) for r in a.refs + b.refs) and pair not in seen:
                    seen.add(pair)
                    out.append((lk, a, b))
    return out


def load_all(conn: sqlite3.Connection, job_id: str) -> list[Correlation]:
    """Every live stored summary of the job, oldest first."""
    cond, args = _live(job_id)
    return [Correlation.model_validate_json(raw) for (raw,) in conn.execute(
        f"SELECT record_json FROM correlation_summaries WHERE {cond} ORDER BY computed_at, summary_key", args)]
