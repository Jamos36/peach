"""Analyst-selected findings (08A): the only discovery output that persists.

A stored finding holds the Finding contract (claims with event references, comparison, uncertainty, contrary and
missing evidence, model provenance, analyst disposition) plus its statistical basis (the candidate: numbers,
labels, dates and source ids). Never event content: claims cite EventRefs and evidence is re-read live through
the run's evidence lookup. Each edit writes a new version; earlier versions stay readable.
"""

import hashlib
import sqlite3
from typing import Literal

from argus.contracts import Claim, Contract, Finding, Interval, UtcDatetime
from argus.db import now_utc, retention_expiry, ts

from .candidates import Candidate


class RemovedClaim(Contract):
    """A claim taken out of the active claim set (08C), kept visible with who removed it and why."""

    claim: Claim
    by: Literal["challenge", "analyst"]
    reason: str  # machine code (challenge) or the analyst's reason
    record_id: str  # finding_challenges entry
    at: UtcDatetime


ANALYST_SELECTION = "analyst_selection"


class AnalystSelection(Contract):
    """Basis of a finding kept from analyst-selected evidence without a ranked window (21B). It carries no statistic:
    no rank, magnitude, persistence or corroboration is invented for it. It can never publish."""

    kind: Literal["analyst_selection"] = ANALYST_SELECTION
    job_id: str
    subject_ref: str
    period: Interval
    source_ids: tuple[str, ...]


Basis = Candidate | AnalystSelection


class FindingBody(Contract):
    """findings.body_json."""

    finding: Finding
    candidate_id: str  # the candidate's id, or ANALYST_SELECTION
    basis: Basis
    review_state: Literal["complete", "failed", "unavailable", "not_requested"]
    request_hash: str  # idempotency: the creating request body
    removed_claims: tuple[RemovedClaim, ...] = ()  # 08C: carried to later versions


class StoredFinding(Contract):
    finding: Finding
    case_id: str
    job_id: str
    candidate_id: str
    basis: Basis
    review_state: str
    created_by: str
    created_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    latest_version: int
    removed_claims: tuple[RemovedClaim, ...] = ()


def finding_id(user_id: str, idempotency_key: str) -> str:
    return "fnd-" + hashlib.sha256(f"{user_id}|{idempotency_key}".encode()).hexdigest()[:20]


def _stored(row: sqlite3.Row, latest: int) -> StoredFinding:
    body = FindingBody.model_validate_json(row["body_json"])
    return StoredFinding(finding=body.finding, case_id=row["case_id"], job_id=row["job_id"],
                         candidate_id=body.candidate_id, basis=body.basis, review_state=body.review_state,
                         created_by=row["created_by"], created_at=row["created_at"], expires_at=row["expires_at"],
                         latest_version=latest, removed_claims=body.removed_claims)


def insert(conn: sqlite3.Connection, case_id: str, job_id: str, body: FindingBody, user_id: str) -> None:
    conn.execute("INSERT INTO findings (id, version, case_id, job_id, body_json, created_by, created_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (body.finding.finding_id, body.finding.version, case_id, job_id, body.model_dump_json(), user_id,
                  ts(now_utc()), retention_expiry(conn, "findings")))


def body(conn: sqlite3.Connection, fid: str, version: int) -> FindingBody | None:
    row = conn.execute("SELECT body_json FROM findings WHERE id = ? AND version = ?", (fid, version)).fetchone()
    return FindingBody.model_validate_json(row[0]) if row else None


def latest_version(conn: sqlite3.Connection, fid: str) -> int | None:
    return conn.execute("SELECT max(version) FROM findings WHERE id = ?", (fid,)).fetchone()[0]


def load(conn: sqlite3.Connection, fid: str, version: int | None = None) -> StoredFinding | None:
    latest = latest_version(conn, fid)
    if latest is None:
        return None
    row = conn.execute("SELECT * FROM findings WHERE id = ? AND version = ?", (fid, version or latest)).fetchone()
    return _stored(row, latest) if row else None


def versions(conn: sqlite3.Connection, fid: str) -> list[StoredFinding]:
    latest = latest_version(conn, fid)
    return [_stored(r, latest) for r in conn.execute("SELECT * FROM findings WHERE id = ? ORDER BY version", (fid,))]


def for_case(conn: sqlite3.Connection, case_id: str, job_id: str | None = None) -> list[StoredFinding]:
    """Latest version of every finding of the case (optionally of one job), oldest first."""
    rows = conn.execute(
        "SELECT f.* FROM findings f JOIN (SELECT id, max(version) AS v FROM findings WHERE case_id = ? GROUP BY id) m "
        "ON f.id = m.id AND f.version = m.v WHERE (? IS NULL OR f.job_id = ?) ORDER BY f.created_at, f.id",
        (case_id, job_id, job_id))
    return [_stored(r, r["version"]) for r in rows]
