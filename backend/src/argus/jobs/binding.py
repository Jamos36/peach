"""Source binding for single-source investigations (05A): approved scope + source configuration -> adapter.

Shared by the read-only estimate, the worker binder and the event explorer, so all three apply the same gate in
the same order: scope first (argus.cases.scopes.check_scope), then source configuration, module availability and
identity mode, and only then the adapter factory. Nothing here queries a source.

Adapter factories follow the argus.adapters convention: `from_source_config(cfg, settings, *, run_id, stage,
quota_check)` (quota_check: the job's scratch quota check, called while staging copies into scratch).
Identity (source option `subject_identity`, required):
- "direct": the source's subject field holds the authorized subject id itself.
- "directory": aliases come from an identity directory (`directory()` provider) for the namespace in option
  `identity_namespace`, via identity.scope_aliases. Only aliases resolving to the subject for the whole run
  interval are bound; anything time-bounded, shared, ambiguous or case-folded is refused (window splitting per
  alias belongs to 04B), never widened.
"""

import importlib
import sqlite3
from collections.abc import Callable
from typing import Protocol

from argus.adapters.common import DefinitionUnavailable, MappingNotApproved
from argus.adapters.file_export import FileRejected
from argus.cases.scopes import Scope, ScopeDenied, check_scope
from argus.contracts import Interval, RunPlan, SourceAdapter
from argus.db import Database, SourceConfig, get_source
from argus.identity import Directory, scope_aliases
from argus.net import EgressDenied
from argus.pipeline import SourceBinding
from argus.registry import MANIFESTS
from argus.settings import Settings
from argus.worker import JobContext, JobFailed

from . import get_job

# Normalized targets requested from sources (top-level names; "process" covers process.*).
RUN_FIELDS = ("source_event_id", "tenant", "device_ref", "action", "resource", "outcome", "process")


class AdapterFactory(Protocol):
    def __call__(self, cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                 stage: bool = False, quota_check: Callable[[], object] | None = None) -> SourceAdapter: ...


DirectoryProvider = Callable[[], Directory | None]


class SourceUnavailable(Exception):
    """The source cannot be bound. `code` is a stable machine code; no configuration or content is carried."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_PACKAGES = {m.id: m.package for m in MANIFESTS if m.package.startswith("argus.adapters.")}


def default_factory(cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                    stage: bool = False, quota_check: Callable[[], object] | None = None) -> SourceAdapter:
    package = _PACKAGES.get(cfg.kind)
    if package is None:
        raise SourceUnavailable("unknown_source_kind")
    factory = getattr(importlib.import_module(package), "from_source_config", None)
    if factory is None:
        raise SourceUnavailable("factory_unavailable")
    return factory(cfg, settings, run_id=run_id, stage=stage, quota_check=quota_check)


def subject_refs(cfg: SourceConfig, subjects: tuple[str, ...], interval: Interval,
                 directory: DirectoryProvider | None = None) -> tuple[str, ...]:
    """Values of the source's subject field to query for the approved subjects. Raises SourceUnavailable."""
    mode = cfg.options.get("subject_identity")
    if mode == "direct":
        return tuple(sorted(set(subjects)))
    if mode != "directory":
        raise SourceUnavailable("subject_identity_unset")
    namespace = cfg.options.get("identity_namespace")
    if not isinstance(namespace, str) or not namespace:
        raise SourceUnavailable("identity_namespace_unset")
    d = directory() if directory else None
    if d is None:
        raise SourceUnavailable("directory_unavailable")
    scope = scope_aliases(d, subjects, interval, {cfg.id: namespace})
    if not scope.queries or scope.excluded or scope.shortages:
        raise SourceUnavailable("alias_coverage_partial")
    if any(q.case_insensitive or q.interval != interval for q in scope.queries):
        raise SourceUnavailable("alias_time_bounded")
    return tuple(sorted({q.alias for q in scope.queries}))


def load_source(conn: sqlite3.Connection, source_id: str) -> SourceConfig:
    cfg = get_source(conn, source_id)
    if cfg is None:
        raise SourceUnavailable("source_not_configured")
    return cfg


def build_adapter(factory: AdapterFactory, cfg: SourceConfig, settings: Settings, **kw) -> SourceAdapter:
    """Call the factory, mapping configuration failures to SourceUnavailable codes."""
    try:
        return factory(cfg, settings, **kw)
    except (SourceUnavailable, DefinitionUnavailable) as e:
        raise SourceUnavailable(e.code) from None
    except FileRejected as e:
        raise SourceUnavailable(e.reason) from None
    except MappingNotApproved:
        raise SourceUnavailable("definition_not_approved") from None
    except EgressDenied:
        raise SourceUnavailable("egress_denied") from None
    except (ValueError, OSError):
        raise SourceUnavailable("source_config_invalid") from None


def check_plan_scope(conn: sqlite3.Connection, plan: RunPlan, case_id: str, source_id: str,
                     interval: Interval | None = None) -> Scope:
    """The frozen plan, for one of its sources, still inside its approved scope. Raises ScopeDenied."""
    if source_id not in plan.source_ids:
        raise ScopeDenied("source_out_of_scope")
    return check_scope(conn, plan.scope_ref, case_id=case_id, subject_ids=plan.subject_ids, source_ids=(source_id,),
                       interval=interval or plan.interval)


def make_binder(settings: Settings, db: Database, factory: AdapterFactory = default_factory,
                directory: DirectoryProvider | None = None):
    """pipeline Binder: re-checks the approved scope at run time (an expired or changed scope fails the job before
    any query), then stages and binds the source for this run."""

    def bind(ctx: JobContext, source_id: str) -> SourceBinding:
        with db.transaction() as conn:
            try:
                check_plan_scope(conn, ctx.plan, get_job(conn, ctx.job_id)["case_id"], source_id)
                cfg = load_source(conn, source_id)
            except ScopeDenied as e:
                raise JobFailed(e.code) from None
            except SourceUnavailable as e:
                raise JobFailed(e.code) from None
        try:
            refs = subject_refs(cfg, ctx.plan.subject_ids, ctx.plan.interval, directory)
            adapter = build_adapter(factory, cfg, settings, run_id=ctx.run_id, stage=True,
                                    quota_check=ctx.check_scratch)
        except SourceUnavailable as e:
            raise JobFailed(e.code) from None
        return SourceBinding(adapter, refs, RUN_FIELDS)

    return bind
