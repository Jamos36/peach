-- Versioned detection rules (15B). Definitions are data (argus.rules.RuleDefinition): typed predicates over stored run
-- outputs, thresholds, dedup, cooldown, severity hint and an optional model-judgment configuration; never code and
-- never record content. Revisions are immutable and content-hashed; approvals bind to one revision and its hash.
-- Replay and shadow results hold counts per day, job ids and a bounded sample of references; never alerts.

CREATE TABLE rules (
    id TEXT PRIMARY KEY,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE rule_revisions (
    rule_id TEXT NOT NULL REFERENCES rules(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    content_hash TEXT NOT NULL,            -- sha256 of the canonical definition JSON
    definition_json TEXT NOT NULL,         -- argus.rules.RuleDefinition
    origin TEXT NOT NULL CHECK (origin IN ('analyst', 'model_proposal')),
    state TEXT NOT NULL CHECK (state IN ('draft', 'proposed', 'approved_for_shadow', 'superseded')),
    author TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    proposed_at TEXT,
    PRIMARY KEY (rule_id, revision),
    CHECK (origin = 'analyst' OR state IN ('draft', 'superseded'))  -- a model proposal is never proposed/approved
);

CREATE TRIGGER rule_revisions_immutable BEFORE UPDATE OF rule_id, revision, content_hash, definition_json, origin,
    author ON rule_revisions
BEGIN
    SELECT RAISE(ABORT, 'rule revisions are immutable');
END;

CREATE TABLE rule_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    revision_hash TEXT NOT NULL,           -- the exact hash the approver reviewed
    level TEXT NOT NULL CHECK (level IN ('shadow', 'limited_rollout')),  -- limited_rollout: 15C
    approver TEXT NOT NULL REFERENCES users(id),
    approved_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_reason TEXT,
    FOREIGN KEY (rule_id, revision) REFERENCES rule_revisions(rule_id, revision)
);
CREATE INDEX rule_approvals_revision ON rule_approvals (rule_id, revision);

-- An approval names the revision's own hash and never comes from its author.
CREATE TRIGGER rule_approvals_bind BEFORE INSERT ON rule_approvals
WHEN NOT EXISTS (SELECT 1 FROM rule_revisions r WHERE r.rule_id = NEW.rule_id AND r.revision = NEW.revision
                 AND r.content_hash = NEW.revision_hash AND r.author <> NEW.approver AND r.origin = 'analyst')
BEGIN
    SELECT RAISE(ABORT, 'approval must bind to the revision hash and come from someone other than its author');
END;

CREATE TABLE rule_replays (
    id TEXT PRIMARY KEY,
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    revision_hash TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES users(id),
    job_ids_json TEXT NOT NULL,            -- runs replayed (case membership is checked on read)
    result_json TEXT NOT NULL,             -- argus.rules.replay.ReplayResult: counts per day, never alerts
    created_at TEXT NOT NULL,
    expires_at TEXT,
    FOREIGN KEY (rule_id, revision) REFERENCES rule_revisions(rule_id, revision)
);

-- Shadow evaluation: one row per evaluated job (idempotent across resumes), counts per day, a bounded sample of
-- references per day and per-subject cooldown state. Samples and cooldowns expire with the job's checkpoints.
CREATE TABLE rule_shadow_runs (
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    revision_hash TEXT NOT NULL,
    state TEXT NOT NULL,                   -- evaluated | inputs_unavailable | analytics state code
    reason TEXT,
    matches INTEGER NOT NULL DEFAULT 0,
    would_alert INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    cooled INTEGER NOT NULL DEFAULT 0,
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (rule_id, revision, job_id)
);

CREATE TABLE rule_shadow_days (
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    day TEXT NOT NULL,                     -- ISO date
    matches INTEGER NOT NULL,
    would_alert INTEGER NOT NULL,
    duplicates INTEGER NOT NULL,
    cooled INTEGER NOT NULL,
    PRIMARY KEY (rule_id, revision, day)
);

CREATE TABLE rule_shadow_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    day TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    subject_ref TEXT NOT NULL,
    refs_json TEXT NOT NULL                -- opaque output references (no record content)
);
CREATE INDEX rule_shadow_samples_day ON rule_shadow_samples (rule_id, revision, day);

CREATE TABLE rule_shadow_cooldowns (
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    subject_ref TEXT NOT NULL,
    last_day TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    PRIMARY KEY (rule_id, revision, subject_ref)
);

CREATE TRIGGER rule_shadow_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM rule_shadow_samples WHERE job_id = OLD.job_id;
    DELETE FROM rule_shadow_cooldowns WHERE job_id = OLD.job_id;
END;

-- Publication guard in the database (argus.rules.guard.may_publish_rule is the code guard): an alert naming a rule
-- needs a live limited_rollout approval (15C) bound to that revision's hash. No such approval can be created yet.
CREATE TRIGGER alerts_rule_requires_rollout BEFORE INSERT ON alerts
WHEN NEW.rule_ref IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM rule_approvals a JOIN rule_revisions r ON r.rule_id = a.rule_id AND r.revision = a.revision
    WHERE NEW.rule_ref = r.rule_id || '@' || r.revision AND a.revision_hash = r.content_hash
      AND a.level = 'limited_rollout' AND a.revoked_at IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'rule_not_approved_for_rollout');
END;

CREATE TRIGGER alerts_rule_ref_fixed BEFORE UPDATE OF rule_ref ON alerts
WHEN NEW.rule_ref IS NOT OLD.rule_ref
BEGIN
    SELECT RAISE(ABORT, 'rule_ref cannot change');
END;

INSERT INTO role_permissions (role, permission) VALUES
    ('analyst', 'rules.read'), ('analyst', 'rules.write'),
    ('approver', 'rules.read'), ('approver', 'rules.approve');
