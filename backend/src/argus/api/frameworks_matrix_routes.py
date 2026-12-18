"""Framework coverage matrices (13C). Needs the frameworks module (424 otherwise) and investigations.read.

    GET /frameworks                                           imported snapshots per framework (active and versions)
    GET /frameworks/{framework}/matrix[?version=]             tactic columns, technique cells, six dimensions each
    GET /frameworks/{framework}/matrix/{external_id}[?version=]  one cell: sources, rules, validation, findings
    POST /frameworks/import  {framework, path, sha256, version}  admin import of a supplied snapshot (21B)

Dimensions are computed per request (argus.frameworks.matrix) and never merged: knowledge from the snapshot,
data availability from the site's approved data-source mapping joined with live source status (04D) and module
availability, rule implementation and validation from 15B rules and 13B mapping rules (rules module and
rules.read; otherwise `unknown`), observation and confirmation from finding mappings of the reader's cases only.
Nothing is written: a framework import adds knowledge and a disconnected or disabled source changes availability;
neither touches findings or their mappings.

Site configuration (P-007, no defaults): `<config_dir>/framework_coverage.json`, the approved envelope
`{"approved", "approved_by", "version", "config": CoverageConfig}`; loaded once into `app.state.coverage_config`
(tests set it directly). Without it data availability is `unknown` (`config_unset`).
"""

import sqlite3
from pathlib import Path as FsPath
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import Field

from argus.auth import Conn, Principal, require
from argus.cases import is_member
from argus.contracts import Contract, ErrorEnvelope
from argus.db import audit
from argus.frameworks import ImportRejected, ImportResult, SnapshotRef
from argus.frameworks import matrix as mx
from argus.jobs.runners import _load_site_config
from argus.settings import Settings

from .errors import ApiError
from .frameworks_routes import MODULE, _available, _catalog

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
COVERAGE_FILE = "framework_coverage.json"
_UNSET = object()
FrameworkName = Literal["attack", "atlas"]
Version = Annotated[str | None, Query(pattern=r"^\d+(\.\d+){0,3}$", description="snapshot version; default active")]


class CoverageSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: mx.CoverageConfig


def load_coverage_config(settings: Settings) -> mx.CoverageConfig | None:
    return _load_site_config(settings, COVERAGE_FILE, CoverageSiteConfig, "framework coverage")


def _config(request: Request) -> mx.CoverageConfig | None:
    cfg = getattr(request.app.state, "coverage_config", _UNSET)
    if cfg is _UNSET:
        cfg = request.app.state.coverage_config = load_coverage_config(request.app.state.settings)
    return cfg


def _gate(request: Request) -> None:
    if not _available(request, MODULE):
        raise ApiError(424, "module_unavailable", "the frameworks module is not available", {"module": MODULE})


def _inputs(request: Request, conn: sqlite3.Connection, who: Principal, snapshot: SnapshotRef
            ) -> tuple[mx.Inputs, str]:
    cfg = _config(request)
    states = request.app.state.registry.states

    def module_status(kind: str) -> str | None:
        s = states.get(kind)
        return s.status.value if s is not None else None

    sources = mx.source_states(conn, module_status, cfg) if cfg is not None else {}
    if not _available(request, "rules"):
        rules, reason = None, "module_unavailable"
    elif "rules.read" not in who.permissions:
        rules, reason = None, "permission_missing"
    else:
        def visible(job_id: str) -> bool:
            row = conn.execute("SELECT case_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return row is not None and is_member(conn, row[0], who.user_id)

        rules, reason = mx.rule_inputs(conn, snapshot.framework, _catalog(request).local_mappings(), visible), None
    inp = mx.Inputs(snapshot=snapshot, cfg=cfg, sources=sources, rules=rules, rules_reason=reason,
                    findings=mx.finding_mappings(conn, who.user_id, snapshot))
    return inp, reason or "available"


class FrameworkVersions(Contract):
    active: SnapshotRef | None
    versions: tuple[SnapshotRef, ...]


@router.get("/frameworks")
def frameworks(request: Request, who: Reader) -> dict[str, FrameworkVersions]:
    _gate(request)
    cat = _catalog(request)
    return {fw: FrameworkVersions(active=cat.active(fw), versions=tuple(cat.versions(fw))) for fw in ("attack", "atlas")}


def _snapshot(request: Request, framework: str, version: str | None):
    _gate(request)
    cat = _catalog(request)
    found = cat.entries(framework, version)
    if found is None:
        raise ApiError(404, "not_imported", f"{framework} {version or '(active)'} is not imported",
                       {"framework": framework, "version": version})
    active = cat.active(framework)
    return cat, found[0], found[1], active is not None and active == found[0]


@router.get("/frameworks/{framework}/matrix")
def framework_matrix(framework: FrameworkName, request: Request, conn: Conn, who: Reader,
                     version: Version = None) -> mx.Matrix:
    cat, snap, entries, active = _snapshot(request, framework, version)
    inp, rules_dims = _inputs(request, conn, who, snap)
    return mx.matrix(entries, inp, active, lambda eid: cat.retired(framework, eid, snap.version), rules_dims)


@router.get("/frameworks/{framework}/matrix/{external_id}")
def framework_cell(framework: FrameworkName, request: Request, conn: Conn, who: Reader,
                   external_id: Annotated[str, Path(pattern=r"^(AML\.)?T\d{4}(\.\d{3})?$")],
                   version: Version = None) -> mx.CellDetail:
    _, snap, entries, _ = _snapshot(request, framework, version)
    entry = next((e for e in entries if e.external_id == external_id), None)
    if entry is None or entry.kind not in ("technique", "subtechnique"):
        raise ApiError(404, "not_found", "not found")
    inp, _ = _inputs(request, conn, who, snap)
    return mx.detail(entry, inp)


# Import (21B) ---------------------------------------------------------------------------------------------------

class ImportRequest(Contract):
    framework: FrameworkName
    # Relative to Settings.frameworks_import_dir (the read-only supply mount), e.g. "attack/enterprise-attack.json".
    path: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_.-][A-Za-z0-9_./-]*$")
    sha256: str = Field(min_length=64, max_length=71)  # from the supply manifest (artifacts.toml), checked first
    version: str = Field(pattern=r"^\d+(\.\d+){0,3}$")  # declared bundle version; must match the file


def _supplied_file(settings: Settings, relative: str) -> FsPath:
    root = settings.frameworks_import_dir
    if root is None:
        raise ApiError(409, "frameworks_import_dir_unset", "no frameworks supply directory is configured")
    base = root.resolve()
    target = (base / relative).resolve()
    if not target.is_relative_to(base):
        raise ApiError(422, "path_outside_import_dir", "the path must stay inside the frameworks supply directory")
    if not target.is_file():
        raise ApiError(422, "file_missing", "no such file in the frameworks supply directory")
    return target


@router.post("/frameworks/import", status_code=201)
def import_framework(body: ImportRequest, request: Request, conn: Conn,
                     who: Annotated[Principal, Depends(require("admin.settings"))]) -> ImportResult:
    """Import a supplied snapshot: the checksum is verified before parsing, the catalog is validated whole and
    activated atomically; any failure leaves the active catalog unchanged. Never contacts the network."""
    _gate(request)
    path = _supplied_file(request.app.state.settings, body.path)
    ref = f"{body.framework}:{body.version}"
    try:
        result = _catalog(request).import_snapshot(body.framework, path, sha256=body.sha256, version=body.version)
    except ImportRejected as e:
        audit(conn, who.user_id, "frameworks.import", "framework", ref, "rejected")
        conn.commit()
        raise ApiError(422, "import_rejected", str(e)) from None
    audit(conn, who.user_id, "frameworks.import", "framework", ref, "imported")
    return result
