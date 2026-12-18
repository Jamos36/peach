"""Workspace preferences (02C): per-user dashboard layout, theme, saved filtered views and bookmarks.

    GET    /workspace                                   the caller's preferences, views and bookmarks
    PUT    /workspace/preferences                       {layout, theme, active_views}
    POST   /workspace/views                             {name, list, filters}
    DELETE /workspace/views/{view_id}
    POST   /workspace/views/{view_id}/restore           filters with every inaccessible id removed, and why
    POST   /workspace/bookmarks                         {kind, target_id, label, subject_ref?, start?, end?}
    DELETE /workspace/bookmarks/{bookmark_id}
    POST   /workspace/bookmarks/{bookmark_id}/open      the target after a fresh access check (404 when gone)

Everything is private to its owner: another user's view or bookmark answers 404 like a missing one. Only UI
choices, object ids, filter values and time windows are stored, never record content. Stored ids are never
trusted on reuse: restoring a view or opening a bookmark rechecks case membership (audited) before anything is
returned, so a reopened workspace never restores a filter on a case the user has since lost.
"""

import json
import sqlite3
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Response
from pydantic import Field, model_validator

from argus.auth import Conn, CurrentPrincipal, Principal, load_in_scope
from argus.contracts import Contract, ErrorEnvelope, RunPlan, UtcDatetime
from argus.db import audit, now_utc, ts

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

ListName = Literal["alerts", "findings", "investigations", "selections"]
Widget = Literal["my_investigations", "runs_attention", "alerts_queue", "findings_review", "source_status",
                 "bookmarks"]
Theme = Literal["system", "light", "dark", "high_contrast"]
BookmarkKind = Literal["investigation", "finding", "alert", "window"]
Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
Code = Annotated[str, Field(min_length=1, max_length=40, pattern=r"^[a-z_]+$")]
Name = Annotated[str, Field(min_length=1, max_length=80)]

DEFAULT_LAYOUT: tuple[Widget, ...] = ("my_investigations", "runs_attention", "alerts_queue", "findings_review",
                                      "source_status", "bookmarks")
MAX_VIEWS = 100
MAX_BOOKMARKS = 200
# What a list needs; a view of a list the user can no longer read is refused rather than half-applied.
LIST_PERMISSION: dict[str, str] = {"alerts": "alerts.read", "findings": "investigations.read",
                                   "investigations": "investigations.read", "selections": "investigations.read"}
KIND_PERMISSION: dict[str, str] = {"investigation": "investigations.read", "finding": "investigations.read",
                                   "alert": "alerts.read", "window": "investigations.read"}
SCOPED_KIND: dict[str, str] = {"investigation": "job", "finding": "finding", "alert": "alert", "window": "job"}
# Filter fields holding ids of case-bound objects, rechecked on every restore.
ID_FILTERS: dict[str, str] = {"case_id": "case", "job_id": "job"}


class ViewFilters(Contract):
    """Filter values and ids only. Unknown keys are refused so nothing else can be parked here."""

    case_id: Id | None = None
    job_id: Id | None = None
    status: Code | None = None
    state: Code | None = None
    assignee: Literal["me", "unassigned"] | None = None
    mode: Literal["test", "production"] | None = None
    text: Annotated[str, Field(max_length=120)] | None = None


class NewView(Contract):
    name: Name
    list: ListName
    filters: ViewFilters

    @model_validator(mode="after")
    def _blank(self):
        if not self.name.strip():
            raise ValueError("name must not be blank")
        return self


class SavedView(Contract):
    view_id: str
    name: str
    list: ListName
    filters: ViewFilters
    created_at: UtcDatetime


class Removed(Contract):
    field: str
    reason: Literal["not_accessible"]


class RestoredView(Contract):
    view_id: str
    name: str
    list: ListName
    filters: ViewFilters  # sanitized: only ids the caller can still reach
    removed: tuple[Removed, ...]


class NewBookmark(Contract):
    kind: BookmarkKind
    target_id: Id  # job id for investigation and window
    label: Name
    subject_ref: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    start: UtcDatetime | None = None
    end: UtcDatetime | None = None

    @model_validator(mode="after")
    def _window(self):
        if not self.label.strip():
            raise ValueError("label must not be blank")
        if self.kind == "window":
            if self.start is None or self.end is None or self.end <= self.start:
                raise ValueError("a window needs start before end")
        elif self.start is not None or self.end is not None or self.subject_ref is not None:
            raise ValueError("only a window bookmark carries a subject and times")
        return self


class Bookmark(Contract):
    bookmark_id: str
    kind: BookmarkKind
    target_id: str
    label: str
    subject_ref: str | None
    start: UtcDatetime | None
    end: UtcDatetime | None
    created_at: UtcDatetime


class Preferences(Contract):
    layout: tuple[Widget, ...] = Field(max_length=len(DEFAULT_LAYOUT))
    theme: Theme
    active_views: dict[ListName, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique(self):
        if len(set(self.layout)) != len(self.layout):
            raise ValueError("a widget appears once")
        return self


class Workspace(Preferences):
    views: tuple[SavedView, ...]
    bookmarks: tuple[Bookmark, ...]


def _prefs(conn: sqlite3.Connection, user_id: str) -> Preferences:
    r = conn.execute("SELECT * FROM workspace_prefs WHERE user_id = ?", (user_id,)).fetchone()
    if r is None:
        return Preferences(layout=DEFAULT_LAYOUT, theme="system")
    return Preferences(layout=tuple(json.loads(r["layout_json"])), theme=r["theme"],
                       active_views=json.loads(r["active_views_json"]))


def _view(r: sqlite3.Row) -> SavedView:
    return SavedView(view_id=r["id"], name=r["name"], list=r["list"],
                     filters=ViewFilters.model_validate_json(r["filters_json"]), created_at=r["created_at"])


def _bookmark(r: sqlite3.Row) -> Bookmark:
    return Bookmark(bookmark_id=r["id"], kind=r["kind"], target_id=r["target_id"], label=r["label"],
                    subject_ref=r["subject_ref"], start=r["start_at"], end=r["end_at"], created_at=r["created_at"])


def _workspace(conn: sqlite3.Connection, user_id: str) -> Workspace:
    views = conn.execute("SELECT * FROM workspace_views WHERE user_id = ? ORDER BY created_at, id",
                         (user_id,)).fetchall()
    marks = conn.execute("SELECT * FROM workspace_bookmarks WHERE user_id = ? ORDER BY created_at, id",
                         (user_id,)).fetchall()
    prefs = _prefs(conn, user_id)
    own = {r["id"] for r in views}
    active = {k: v for k, v in prefs.active_views.items() if v in own}  # a deleted view is no longer active
    return Workspace(layout=prefs.layout, theme=prefs.theme, active_views=active,
                     views=tuple(_view(r) for r in views), bookmarks=tuple(_bookmark(r) for r in marks))


def _own(conn: sqlite3.Connection, table: str, object_id: str, user_id: str) -> sqlite3.Row:
    r = conn.execute(f"SELECT * FROM {table} WHERE id = ? AND user_id = ?", (object_id, user_id)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "not found")
    return r


def _permitted(who: Principal, permission: str) -> None:
    if permission not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": permission})


def _reachable(conn: sqlite3.Connection, who: Principal, kind: str, object_id: str, action: str) -> bool:
    try:
        load_in_scope(conn, who, kind, object_id, action=action)
    except ApiError:
        return False
    return True


@router.get("/workspace")
def get_workspace(conn: Conn, who: CurrentPrincipal) -> Workspace:
    return _workspace(conn, who.user_id)


@router.put("/workspace/preferences")
def put_preferences(body: Preferences, conn: Conn, who: CurrentPrincipal) -> Workspace:
    for view_id in body.active_views.values():
        _own(conn, "workspace_views", view_id, who.user_id)
    conn.execute("INSERT INTO workspace_prefs (user_id, layout_json, theme, active_views_json, updated_at) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET layout_json = excluded.layout_json, "
                 "theme = excluded.theme, active_views_json = excluded.active_views_json, "
                 "updated_at = excluded.updated_at",
                 (who.user_id, json.dumps(list(body.layout)), body.theme, json.dumps(body.active_views),
                  ts(now_utc())))
    return _workspace(conn, who.user_id)


@router.post("/workspace/views", status_code=201)
def create_view(body: NewView, conn: Conn, who: CurrentPrincipal) -> SavedView:
    _permitted(who, LIST_PERMISSION[body.list])
    if conn.execute("SELECT count(*) FROM workspace_views WHERE user_id = ?", (who.user_id,)).fetchone()[0] \
            >= MAX_VIEWS:
        raise ApiError(409, "limit_reached", "remove a saved view first", {"limit": MAX_VIEWS})
    # Saving never records an id the user cannot reach.
    for field, kind in ID_FILTERS.items():
        value = getattr(body.filters, field)
        if value is not None and not _reachable(conn, who, kind, value, "workspace.view_save"):
            raise ApiError(404, "not_found", "not found", {"field": field})
    vid = f"view-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO workspace_views (id, user_id, name, list, filters_json, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (vid, who.user_id, body.name.strip(), body.list, body.filters.model_dump_json(exclude_none=True),
                  ts(now_utc())))
    return _view(_own(conn, "workspace_views", vid, who.user_id))


@router.delete("/workspace/views/{view_id}", status_code=204)
def delete_view(view_id: str, conn: Conn, who: CurrentPrincipal) -> Response:
    _own(conn, "workspace_views", view_id, who.user_id)
    conn.execute("DELETE FROM workspace_views WHERE id = ?", (view_id,))
    return Response(status_code=204)


@router.post("/workspace/views/{view_id}/restore")
def restore_view(view_id: str, conn: Conn, who: CurrentPrincipal) -> RestoredView:
    """The saved filters after a fresh scope check: ids the caller can no longer reach are dropped, with why."""
    v = _view(_own(conn, "workspace_views", view_id, who.user_id))
    _permitted(who, LIST_PERMISSION[v.list])
    data = v.filters.model_dump(exclude_none=True)
    removed: list[Removed] = []
    for field, kind in ID_FILTERS.items():
        if field in data and not _reachable(conn, who, kind, data[field], "workspace.view_restore"):
            del data[field]
            removed.append(Removed(field=field, reason="not_accessible"))
    audit(conn, who.user_id, "workspace.view_restore", "workspace_view", view_id,
          "granted" if not removed else f"removed_{len(removed)}")
    return RestoredView(view_id=v.view_id, name=v.name, list=v.list, filters=ViewFilters(**data),
                        removed=tuple(removed))


def _check_target(conn: sqlite3.Connection, who: Principal, kind: str, target_id: str, action: str,
                  subject_ref: str | None = None, start=None, end=None) -> None:
    _permitted(who, KIND_PERMISSION[kind])
    row = load_in_scope(conn, who, SCOPED_KIND[kind], target_id, action=action)
    if kind == "window":
        plan = RunPlan.model_validate_json(row["plan_json"])
        if subject_ref is not None and subject_ref not in plan.subject_ids:
            raise ApiError(422, "subject_not_in_run", "the subject is not a subject of this run")
        if start < plan.interval.start or end > plan.interval.end:
            raise ApiError(422, "outside_run_interval", "the window must lie inside the run interval")


@router.post("/workspace/bookmarks", status_code=201)
def create_bookmark(body: NewBookmark, conn: Conn, who: CurrentPrincipal) -> Bookmark:
    _check_target(conn, who, body.kind, body.target_id, "workspace.bookmark_save", body.subject_ref, body.start,
                  body.end)
    if conn.execute("SELECT count(*) FROM workspace_bookmarks WHERE user_id = ?", (who.user_id,)).fetchone()[0] \
            >= MAX_BOOKMARKS:
        raise ApiError(409, "limit_reached", "remove a bookmark first", {"limit": MAX_BOOKMARKS})
    bid = f"bm-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO workspace_bookmarks (id, user_id, kind, target_id, subject_ref, start_at, end_at, "
                 "label, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (bid, who.user_id, body.kind, body.target_id, body.subject_ref, body.start and ts(body.start),
                  body.end and ts(body.end), body.label.strip(), ts(now_utc())))
    return _bookmark(_own(conn, "workspace_bookmarks", bid, who.user_id))


@router.delete("/workspace/bookmarks/{bookmark_id}", status_code=204)
def delete_bookmark(bookmark_id: str, conn: Conn, who: CurrentPrincipal) -> Response:
    _own(conn, "workspace_bookmarks", bookmark_id, who.user_id)
    conn.execute("DELETE FROM workspace_bookmarks WHERE id = ?", (bookmark_id,))
    return Response(status_code=204)


@router.post("/workspace/bookmarks/{bookmark_id}/open")
def open_bookmark(bookmark_id: str, conn: Conn, who: CurrentPrincipal) -> Bookmark:
    """The bookmark once its target is reachable again now; 404 (audited) when it no longer is."""
    b = _bookmark(_own(conn, "workspace_bookmarks", bookmark_id, who.user_id))
    _check_target(conn, who, b.kind, b.target_id, "workspace.bookmark_open", b.subject_ref, b.start, b.end)
    return b
