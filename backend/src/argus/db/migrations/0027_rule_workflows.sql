-- Detection workflows (15D): versioned, validated graphs of steps from a fixed registry (argus.rules.workflow),
-- bound to one approved scope. Definitions are data (step types, ids, rule revisions, source ids, an assignee),
-- never code and never record content. Revisions are immutable and content-hashed; approvals bind to one revision
-- and its hash and never come from its author. Workflows never publish (rule publication stays 15C-gated).

CREATE TABLE rule_workflows (
    id TEXT PRIMARY KEY,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE rule_workflow_revisions (
    workflow_id TEXT NOT NULL REFERENCES rule_workflows(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    content_hash TEXT NOT NULL,            -- sha256 of the canonical definition JSON
    definition_json TEXT NOT NULL,         -- argus.rules.workflow.WorkflowDefinition
    state TEXT NOT NULL CHECK (state IN ('draft', 'proposed', 'approved', 'superseded')),
    author TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    proposed_at TEXT,
    PRIMARY KEY (workflow_id, revision)
);

CREATE TRIGGER rule_workflow_revisions_immutable BEFORE UPDATE OF workflow_id, revision, content_hash,
    definition_json, author ON rule_workflow_revisions
BEGIN
    SELECT RAISE(ABORT, 'workflow revisions are immutable');
END;

CREATE TABLE rule_workflow_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workflow_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    revision_hash TEXT NOT NULL,           -- the exact hash the approver reviewed
    approver TEXT NOT NULL REFERENCES users(id),
    approved_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_reason TEXT,
    FOREIGN KEY (workflow_id, revision) REFERENCES rule_workflow_revisions(workflow_id, revision)
);
CREATE INDEX rule_workflow_approvals_revision ON rule_workflow_approvals (workflow_id, revision);

CREATE TRIGGER rule_workflow_approvals_bind BEFORE INSERT ON rule_workflow_approvals
WHEN NOT EXISTS (SELECT 1 FROM rule_workflow_revisions r WHERE r.workflow_id = NEW.workflow_id
                 AND r.revision = NEW.revision AND r.content_hash = NEW.revision_hash AND r.author <> NEW.approver)
BEGIN
    SELECT RAISE(ABORT, 'approval must bind to the revision hash and come from someone other than its author');
END;
