"""Timeline annotations (10B): analyst notes on a time point or window of a run. Case members only.

    GET    /investigations/{job_id}/annotations[?subject=&from=&to=]   notes overlapping the window, by start
    POST   /investigations/{job_id}/annotations                        {text, start, end?, subject_ref?, source_id?}
    PATCH  /investigations/{job_id}/annotations/{annotation_id}        {text, expected_version}  (author only)
    DELETE /investigations/{job_id}/annotations/{annotation_id}        (author only)

A note is the analyst's own text, kept for the life of the case and shown as its own layer (kind analyst_note).
It never alters checkpoints, analytics, candidates, findings or evidence, and is never input to a model. Subjects
and sources must belong to the run and times must lie inside the run interval (never widened). Writes are
audited with metadata only.
"""

import sqlite3
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field, model_validator

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope, RunPlan, UtcDatetime
from argus.db import audit, now_utc, ts

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
MAX_NOTES = 1000


class NewAnnotation(Contract):
    text: Text
    start: UtcDatetime
    end: UtcDatetime | None = None  # None: a time point
    subject_ref: str | None = Field(default=None, min_length=1, max_length=256)  # None: the whole run
    source_id: str | None = Field(default=None, min_length=1, max_length=64)  # None: all sources

    @model_validator(mode="after")
    def _order(self):
        if not self.text.strip():
            raise ValueError("text must not be blank")
        if self.end is not None and self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class AnnotationEdit(Contract):
    text: Text
    expected_version: int = Field(ge=1)  # the version the analyst edited; stale -> 409

    @model_validator(mode="after")
    def _blank(self):
        if not self.text.strip():
            raise ValueError("text must not be blank")
        return self


class Annotation(Contract):
    annotation_id: str
    job_id: str
    kind: Literal["analyst_note"] = "analyst_note"  # never an observed fact or a model hypothesis
    subject_ref: str | None
    source_id: str | None
    start: UtcDatetime
    end: UtcDatetime | None
    text: str
    author: str  # user id
    author_name: str | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    version: int


class AnnotationsView(Contract):
    job_id: str
    total: int
    annotations: tuple[Annotation, ...]


def _view(r: sqlite3.Row) -> Annotation:
    return Annotation(annotation_id=r["id"], job_id=r["job_id"], subject_ref=r["subject_ref"], source_id=r["source_id"],
                      start=r["start_at"], end=r["end_at"], text=r["text"], author=r["author"],
                      author_name=r["username"], created_at=r["created_at"], updated_at=r["updated_at"],
                      version=r["version"])


_SELECT = "SELECT a.*, u.username FROM annotations a LEFT JOIN users u ON u.id = a.author"


def _job(conn: sqlite3.Connection, who: Principal, job_id: str, action: str) -> tuple[sqlite3.Row, RunPlan]:
    row = load_in_scope(conn, who, "job", job_id, action=action)
    return row, RunPlan.model_validate_json(row["plan_json"])


def _one(conn: sqlite3.Connection, job_id: str, annotation_id: str) -> sqlite3.Row:
    r = conn.execute(f"{_SELECT} WHERE a.id = ? AND a.job_id = ?", (annotation_id, job_id)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "not found")
    return r


def _own(conn: sqlite3.Connection, who: Principal, r: sqlite3.Row, action: str) -> None:
    if r["author"] != who.user_id:
        audit(conn, who.user_id, action, "annotation", r["id"], "denied")
        conn.commit()
        raise ApiError(403, "not_author", "only the author can change or remove a note")


@router.get("/investigations/{job_id}/annotations")
def list_annotations(job_id: str, conn: Conn, who: Reader,
                     subject: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
                     start: Annotated[datetime | None, Query(alias="from")] = None,
                     end: Annotated[datetime | None, Query(alias="to")] = None) -> AnnotationsView:
    """Notes overlapping [from, to). With `subject`: that subject's notes and whole-run notes."""
    _job(conn, who, job_id, "annotations.read")
    sql, args = f"{_SELECT} WHERE a.job_id = ?", [job_id]
    if subject is not None:
        sql += " AND (a.subject_ref = ? OR a.subject_ref IS NULL)"
        args.append(subject)
    if end is not None:
        sql += " AND a.start_at < ?"
        args.append(ts(_aware(end)))
    if start is not None:
        sql += " AND coalesce(a.end_at, a.start_at) >= ?"
        args.append(ts(_aware(start)))
    rows = conn.execute(sql + " ORDER BY a.start_at, a.created_at LIMIT ?", (*args, MAX_NOTES + 1)).fetchall()
    total = conn.execute(f"SELECT count(*) FROM ({sql})", args).fetchone()[0] if len(rows) > MAX_NOTES else len(rows)
    return AnnotationsView(job_id=job_id, total=total, annotations=tuple(_view(r) for r in rows[:MAX_NOTES]))


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ApiError(422, "invalid_time", "times need a UTC offset")
    return dt


@router.post("/investigations/{job_id}/annotations", status_code=201)
def create_annotation(job_id: str, body: NewAnnotation, conn: Conn, who: Writer) -> Annotation:
    row, plan = _job(conn, who, job_id, "annotations.create")
    if body.subject_ref is not None and body.subject_ref not in plan.subject_ids:
        audit(conn, who.user_id, "annotations.create", "job", job_id, "subject_not_in_run")
        conn.commit()
        raise ApiError(422, "subject_not_in_run", "the subject is not a subject of this run")
    if body.source_id is not None and body.source_id not in plan.source_ids:
        raise ApiError(422, "source_not_in_run", "the source is not a source of this run")
    if not plan.interval.contains(body.start) or (body.end is not None and body.end > plan.interval.end):
        raise ApiError(422, "outside_run_interval", "notes must lie inside the run interval")
    now = ts(now_utc())
    aid = f"ann-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO annotations (id, case_id, job_id, subject_ref, source_id, start_at, end_at, text, "
                 "author, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (aid, row["case_id"], job_id, body.subject_ref, body.source_id, ts(body.start),
                  body.end and ts(body.end), body.text, who.user_id, now, now))
    audit(conn, who.user_id, "annotations.create", "annotation", aid, "granted")
    return _view(_one(conn, job_id, aid))


@router.patch("/investigations/{job_id}/annotations/{annotation_id}")
def edit_annotation(job_id: str, annotation_id: str, body: AnnotationEdit, conn: Conn, who: Writer) -> Annotation:
    _job(conn, who, job_id, "annotations.edit")
    r = _one(conn, job_id, annotation_id)
    _own(conn, who, r, "annotations.edit")
    if r["version"] != body.expected_version:
        raise ApiError(409, "stale_version", "the note changed since it was loaded", {"version": r["version"]})
    conn.execute("UPDATE annotations SET text = ?, updated_at = ?, version = version + 1 WHERE id = ?",
                 (body.text, ts(now_utc()), annotation_id))
    audit(conn, who.user_id, "annotations.edit", "annotation", annotation_id, "granted")
    return _view(_one(conn, job_id, annotation_id))


@router.delete("/investigations/{job_id}/annotations/{annotation_id}", status_code=204)
def delete_annotation(job_id: str, annotation_id: str, conn: Conn, who: Writer) -> Response:
    _job(conn, who, job_id, "annotations.delete")
    r = _one(conn, job_id, annotation_id)
    _own(conn, who, r, "annotations.delete")
    conn.execute("DELETE FROM annotations WHERE id = ?", (annotation_id,))
    audit(conn, who.user_id, "annotations.delete", "annotation", annotation_id, "granted")
    return Response(status_code=204)
