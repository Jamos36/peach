"""Detection workflows (15D): a versioned, validated graph of steps from a fixed registry. Data only, never code.

    defn, issues = validate_workflow(raw, ctx)        # schema, graph and context checks, each issue with a path
    rev = create_workflow(conn, actor, defn)           # draft revision 1, content-hashed (caller validated first)
    propose_workflow / approve_workflow                # approver is not the author and names the reviewed hash

A workflow says what happens to a rule's would-be alert once it exists: a rule match starts it, optional enrichment
(correlation, summaries of the matched run) and model review follow, and routing to the alert review queue ends it.
It is bound to one approved scope of a case and can never reach beyond it: enrichment reads only that scope's
sources and subjects, and routing assigns only reviewers of that case.

Validation rejects unknown step types, cycles, missing steps, rules, sources and modules, and every scope
expansion (sources outside the scope, routing to someone outside the case, a rule testing sources outside it).
Workflows never publish: a would-be alert reaches a workflow only after the rule publication gate (15C,
argus.rules.guard), and nothing in this module creates, raises or sends an alert.

Revisions are immutable; any edit is a new draft that supersedes earlier revisions and revokes their approvals.
"""

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field, PositiveInt

from argus.contracts import Contract, UtcDatetime
from argus.db import audit, now_utc, ts

from .model import PlainText, RuleDefinition, Token
from .store import RuleError
from .validate import Issue, RuleContext, join, rule_issues, schema_issues

StepId = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,40}$")]
Subjects = Literal["matched", "scope"]  # the matched subject, or subjects named in the bound scope; nothing wider
MAX_STEPS = 30


class _Step(Contract):
    id: StepId
    after: tuple[StepId, ...] = Field(default=(), max_length=10)  # predecessors (edges into this step)


class RuleMatch(_Step):
    """Start: would-be alerts of one exact rule revision."""

    type: Literal["rule_match"] = "rule_match"
    rule_id: Token
    revision: PositiveInt


class EnrichCorrelation(_Step):
    """Attach stored correlation chains of the matched run for the given sources and subjects."""

    type: Literal["enrich_correlation"] = "enrich_correlation"
    source_ids: tuple[Token, ...] = Field(min_length=1, max_length=20)
    subjects: Subjects


class EnrichSummary(_Step):
    """Attach the stored run summary for the given subjects."""

    type: Literal["enrich_summary"] = "enrich_summary"
    subjects: Subjects


class ModelReview(_Step):
    """A bounded model review of the would-be alert (prompt and route are part of the revision hash)."""

    type: Literal["model_review"] = "model_review"
    task: Token
    prompt_template: Token
    prompt_version: Token
    route: Token


class RouteQueue(_Step):
    """End: place the alert in the review queue, optionally assigned to a reviewer of the scope's case."""

    type: Literal["route_queue"] = "route_queue"
    queue: Literal["alert_review"]
    assignee: Token | None = None


Step = Annotated[RuleMatch | EnrichCorrelation | EnrichSummary | ModelReview | RouteQueue,
                 Field(discriminator="type")]
STEP_TYPES: dict[str, str] = {  # step type -> capability it needs (argus.registry.manifests)
    "rule_match": "rules.versioned", "enrich_correlation": "correlation.history",
    "enrich_summary": "correlation.history", "model_review": "inference.model", "route_queue": "alerts.manual",
}


class WorkflowDefinition(Contract):
    name: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f]+$")]
    description: PlainText = ""
    scope_id: Token
    steps: tuple[Step, ...] = Field(min_length=1, max_length=MAX_STEPS)


def canonical(defn: WorkflowDefinition) -> str:
    return json.dumps(defn.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def content_hash(defn: WorkflowDefinition) -> str:
    return "sha256:" + hashlib.sha256(canonical(defn).encode()).hexdigest()


# Validation ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ScopeView:
    status: str  # approved | pending | expired
    source_ids: frozenset[str]


@dataclass(frozen=True)
class WorkflowContext:
    sources: frozenset[str]                                       # configured source ids
    capabilities: frozenset[str]
    scope: ScopeView | None                                       # None: missing or not visible to the actor
    rule: Callable[[str, int], RuleDefinition | None]             # a stored rule revision, or None
    assignees: frozenset[str] = frozenset()                       # reviewers of the scope's case


def _shape(raw: Any) -> list[Issue]:
    steps = raw.get("steps") if isinstance(raw, dict) else None
    out = []
    for i, step in enumerate(steps if isinstance(steps, list) else []):
        if not isinstance(step, dict):
            continue
        if step.get("type") not in STEP_TYPES:
            out.append(Issue(path=join("steps", i, "type"), code="unknown_step_type",
                             message=f"unknown step type {step.get('type')!r}; use one of {', '.join(STEP_TYPES)}"))
        subjects = step.get("subjects")
        if subjects is not None and subjects not in ("matched", "scope"):
            out.append(Issue(path=join("steps", i, "subjects"), code="scope_expansion",
                             message="enrichment covers only the matched subject or the subjects of the bound scope"))
    return out


def _cycle(steps: tuple, index: dict[str, int]) -> tuple[list[str], tuple[int, int]] | None:
    """A cycle along `after` edges as step ids, with the (step, after position) of the edge closing it."""
    state: dict[str, int] = {}  # 1 on the stack, 2 done
    stack: list[str] = []

    def visit(sid: str) -> tuple[list[str], tuple[int, int]] | None:
        state[sid] = 1
        stack.append(sid)
        step = steps[index[sid]]
        for j, pred in enumerate(step.after):
            if pred not in index:
                continue
            if state.get(pred) == 1:
                return [*stack[stack.index(pred):], pred], (index[sid], j)
            if pred not in state and (found := visit(pred)):
                return found
        stack.pop()
        state[sid] = 2
        return None

    for s in steps:
        if s.id not in state and (found := visit(s.id)):
            return found
    return None


def graph_issues(defn: WorkflowDefinition) -> list[Issue]:
    steps, out = defn.steps, []
    index: dict[str, int] = {}
    for i, s in enumerate(steps):
        if s.id in index:
            out.append(Issue(path=join("steps", i, "id"), code="duplicate_step", message=f"step id {s.id} repeats"))
        else:
            index[s.id] = i
    successors: dict[str, list[str]] = {s.id: [] for s in steps}
    for i, s in enumerate(steps):
        for j, pred in enumerate(s.after):
            at = join("steps", i, "after", j)
            if pred not in index:
                out.append(Issue(path=at, code="missing_step", message=f"no step {pred} in this workflow"))
            elif pred == s.id:
                out.append(Issue(path=at, code="cycle", message=f"cycle: {s.id} -> {s.id}"))
            else:
                successors[pred].append(s.id)
                if steps[index[pred]].type == "route_queue":
                    out.append(Issue(path=at, code="invalid_order",
                                     message=f"nothing can follow {pred}: routing ends a workflow"))
        if s.type == "rule_match" and s.after:
            out.append(Issue(path=join("steps", i, "after"), code="invalid_order",
                             message="a rule match starts a workflow and has no predecessors"))
        elif s.type != "rule_match" and not s.after:
            out.append(Issue(path=join("steps", i, "after"), code="invalid_order",
                             message=f"{s.type} needs a predecessor; a workflow starts at a rule match"))
    found = _cycle(steps, index)
    if found and not any(i.code == "cycle" for i in out):
        ids, (si, j) = found
        out.append(Issue(path=join("steps", si, "after", j), code="cycle", message="cycle: " + " -> ".join(ids)))
    if not any(s.type == "rule_match" for s in steps):
        out.append(Issue(path="steps", code="missing_trigger", message="a workflow starts at a rule match step"))
    return out


def context_issues(defn: WorkflowDefinition, ctx: WorkflowContext) -> list[Issue]:
    out: list[Issue] = []
    scope = ctx.scope
    if scope is None:
        out.append(Issue(path="scope_id", code="missing_scope", message="no such scope in your cases"))
    elif scope.status != "approved":
        out.append(Issue(path="scope_id", code=f"scope_{scope.status}",
                         message=f"the scope is {scope.status}; a workflow needs an approved, unexpired scope"))
    in_scope = scope.source_ids if scope else frozenset()
    rule_ctx = RuleContext(sources=ctx.sources, capabilities=ctx.capabilities, scope_sources=in_scope)
    for i, s in enumerate(defn.steps):
        at = join("steps", i)
        cap = STEP_TYPES[s.type]
        if cap not in ctx.capabilities:
            out.append(Issue(path=join(at, "type"), code="module_unavailable",
                             message=f"{s.type} needs {cap}, which is not available"))
        if isinstance(s, RuleMatch):
            rule = ctx.rule(s.rule_id, s.revision)
            if rule is None:
                out.append(Issue(path=join(at, "rule_id"), code="missing_rule",
                                 message=f"no rule revision {s.rule_id}@{s.revision}"))
                continue
            for issue in rule_issues(rule, rule_ctx):
                # the rule's own problems, reported on the step that uses it
                out.append(Issue(path=join(at, "rule_id"), code=issue.code,
                                 message=f"{s.rule_id}@{s.revision} {issue.path}: {issue.message}"))
        elif isinstance(s, EnrichCorrelation):
            for j, src in enumerate(s.source_ids):
                p = join(at, "source_ids", j)
                if src not in ctx.sources:
                    out.append(Issue(path=p, code="missing_source", message=f"source {src} is not configured"))
                elif scope is not None and src not in in_scope:
                    out.append(Issue(path=p, code="scope_expansion",
                                     message=f"source {src} is outside the approved scope"))
        elif isinstance(s, RouteQueue) and s.assignee is not None and s.assignee not in ctx.assignees:
            out.append(Issue(path=join(at, "assignee"), code="scope_expansion",
                             message="the assignee must be an alert reviewer in the scope's case"))
    return out


def validate_workflow(raw: Any, ctx: WorkflowContext) -> tuple[WorkflowDefinition | None, list[Issue]]:
    defn, issues = schema_issues(raw, WorkflowDefinition, _shape, frozenset(STEP_TYPES))
    if defn is not None:
        issues += graph_issues(defn) + context_issues(defn, ctx)
    return defn, issues


# Revisions and approvals ---------------------------------------------------------------------------------------

State = Literal["draft", "proposed", "approved", "superseded"]


class WorkflowApproval(Contract):
    approval_id: int
    revision: int
    revision_hash: str
    approver: str
    approved_at: UtcDatetime
    revoked_at: UtcDatetime | None = None
    revoked_reason: str | None = None


class WorkflowRevision(Contract):
    workflow_id: str
    revision: int
    content_hash: str
    definition: WorkflowDefinition
    state: State
    author: str
    created_at: UtcDatetime
    proposed_at: UtcDatetime | None = None
    approvals: tuple[WorkflowApproval, ...] = ()

    def intact(self) -> bool:
        return content_hash(self.definition) == self.content_hash

    def live_approval(self) -> WorkflowApproval | None:
        if not self.intact():
            return None
        return next((a for a in self.approvals if a.revoked_at is None and a.revision_hash == self.content_hash),
                    None)


def _load(conn: sqlite3.Connection, r: sqlite3.Row) -> WorkflowRevision:
    approvals = tuple(WorkflowApproval(approval_id=a["id"], revision=a["revision"], revision_hash=a["revision_hash"],
                                       approver=a["approver"], approved_at=a["approved_at"],
                                       revoked_at=a["revoked_at"], revoked_reason=a["revoked_reason"])
                      for a in conn.execute("SELECT * FROM rule_workflow_approvals WHERE workflow_id = ? AND "
                                            "revision = ? ORDER BY id", (r["workflow_id"], r["revision"])))
    return WorkflowRevision(workflow_id=r["workflow_id"], revision=r["revision"], content_hash=r["content_hash"],
                            definition=WorkflowDefinition.model_validate_json(r["definition_json"]),
                            state=r["state"], author=r["author"], created_at=r["created_at"],
                            proposed_at=r["proposed_at"], approvals=approvals)


def get_workflow_revision(conn: sqlite3.Connection, workflow_id: str, revision: int) -> WorkflowRevision:
    row = conn.execute("SELECT * FROM rule_workflow_revisions WHERE workflow_id = ? AND revision = ?",
                       (workflow_id, revision)).fetchone()
    if row is None:
        raise RuleError(404, "not_found", "not found")
    return _load(conn, row)


def workflow_revisions(conn: sqlite3.Connection, workflow_id: str) -> list[WorkflowRevision]:
    rows = conn.execute("SELECT * FROM rule_workflow_revisions WHERE workflow_id = ? ORDER BY revision",
                        (workflow_id,)).fetchall()
    if not rows:
        raise RuleError(404, "not_found", "not found")
    return [_load(conn, r) for r in rows]


def list_workflows(conn: sqlite3.Connection, visible: Callable[[str], bool]) -> list[WorkflowRevision]:
    """Latest revision of every workflow whose bound scope passes `visible(scope_id)`."""
    rows = conn.execute("SELECT r.* FROM rule_workflow_revisions r WHERE r.revision = (SELECT max(revision) FROM "
                        "rule_workflow_revisions WHERE workflow_id = r.workflow_id) "
                        "ORDER BY r.created_at, r.workflow_id").fetchall()
    return [rev for r in rows if visible((rev := _load(conn, r)).definition.scope_id)]


def _insert(conn: sqlite3.Connection, workflow_id: str, defn: WorkflowDefinition, actor: str) -> WorkflowRevision:
    now = ts(now_utc())
    prior = conn.execute("SELECT max(revision) FROM rule_workflow_revisions WHERE workflow_id = ?",
                         (workflow_id,)).fetchone()[0]
    revision = (prior or 0) + 1
    if prior:  # any edit supersedes earlier revisions and revokes their approvals
        conn.execute("UPDATE rule_workflow_approvals SET revoked_at = ?, revoked_reason = 'superseded' "
                     "WHERE workflow_id = ? AND revoked_at IS NULL", (now, workflow_id))
        conn.execute("UPDATE rule_workflow_revisions SET state = 'superseded' WHERE workflow_id = ? "
                     "AND state <> 'superseded'", (workflow_id,))
    conn.execute("INSERT INTO rule_workflow_revisions (workflow_id, revision, content_hash, definition_json, state, "
                 "author, created_at) VALUES (?, ?, ?, ?, 'draft', ?, ?)",
                 (workflow_id, revision, content_hash(defn), defn.model_dump_json(), actor, now))
    audit(conn, actor, "rule_workflow.revision", "rule_workflow", workflow_id, f"r{revision}")
    return get_workflow_revision(conn, workflow_id, revision)


def create_workflow(conn: sqlite3.Connection, actor: str, defn: WorkflowDefinition) -> WorkflowRevision:
    workflow_id = f"wfl-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO rule_workflows (id, created_by, created_at) VALUES (?, ?, ?)",
                 (workflow_id, actor, ts(now_utc())))
    return _insert(conn, workflow_id, defn, actor)


def new_workflow_revision(conn: sqlite3.Connection, actor: str, workflow_id: str,
                          defn: WorkflowDefinition) -> WorkflowRevision:
    workflow_revisions(conn, workflow_id)  # 404 when missing
    return _insert(conn, workflow_id, defn, actor)


def _refuse(conn: sqlite3.Connection, actor: str, action: str, workflow_id: str, status: int, code: str,
            message: str) -> RuleError:
    audit(conn, actor, action, "rule_workflow", workflow_id, code)
    conn.commit()
    return RuleError(status, code, message)


def propose_workflow(conn: sqlite3.Connection, actor: str, workflow_id: str, revision: int) -> WorkflowRevision:
    rev = get_workflow_revision(conn, workflow_id, revision)
    if rev.state != "draft":
        raise RuleError(409, "invalid_state", f"a {rev.state} revision cannot be proposed")
    conn.execute("UPDATE rule_workflow_revisions SET state = 'proposed', proposed_at = ? WHERE workflow_id = ? "
                 "AND revision = ?", (ts(now_utc()), workflow_id, revision))
    audit(conn, actor, "rule_workflow.propose", "rule_workflow", workflow_id, f"r{revision}")
    return get_workflow_revision(conn, workflow_id, revision)


def approve_workflow(conn: sqlite3.Connection, actor: str, workflow_id: str, revision: int, reviewed_hash: str,
                     issues: list[Issue]) -> WorkflowRevision:
    """Approve exactly the reviewed revision. `issues` is a fresh validation against the current context (a scope
    may have expired or a rule been removed since the draft was saved): any issue refuses the approval."""
    rev = get_workflow_revision(conn, workflow_id, revision)
    action = "rule_workflow.approve"
    if rev.author == actor:
        raise _refuse(conn, actor, action, workflow_id, 403, "self_approval",
                      "the author of a revision cannot approve it")
    if rev.state != "proposed":
        raise _refuse(conn, actor, action, workflow_id, 409, "invalid_state",
                      f"a {rev.state} revision cannot be approved")
    if reviewed_hash != rev.content_hash or not rev.intact():
        raise _refuse(conn, actor, action, workflow_id, 409, "hash_mismatch",
                      "the reviewed hash does not match this revision")
    if issues:
        raise _refuse(conn, actor, action, workflow_id, 409, "invalid_definition",
                      "the revision no longer validates: " + "; ".join(f"{i.path}: {i.code}" for i in issues[:5]))
    now = ts(now_utc())
    conn.execute("INSERT INTO rule_workflow_approvals (workflow_id, revision, revision_hash, approver, approved_at) "
                 "VALUES (?, ?, ?, ?, ?)", (workflow_id, revision, rev.content_hash, actor, now))
    conn.execute("UPDATE rule_workflow_revisions SET state = 'approved' WHERE workflow_id = ? AND revision = ?",
                 (workflow_id, revision))
    audit(conn, actor, action, "rule_workflow", workflow_id, f"r{revision}")
    return get_workflow_revision(conn, workflow_id, revision)
