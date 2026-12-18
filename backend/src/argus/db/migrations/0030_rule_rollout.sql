-- Limited rollout of rule revisions (15C): hash-bound rollout approvals with their evidence and limited scope,
-- activations with per-rule daily ceilings, per-rule and global pause, rollback, suppressed counts per day and
-- operational warnings. Counts and references only: a suppressed match is a counter increment, never a stored
-- alert draft or queue entry. Production publication stays governed by Settings.alerts_production_enabled (D-014).

-- Evidence and limited scope of a limited_rollout approval (one row per rule_approvals row of that level).
CREATE TABLE rule_rollout_approvals (
    approval_id INTEGER PRIMARY KEY REFERENCES rule_approvals(id),
    replay_id TEXT NOT NULL,               -- 15B replay of this exact revision and hash (may later expire)
    shadow_runs INTEGER NOT NULL CHECK (shadow_runs >= 1),  -- evaluated shadow runs at approval time
    forecast_json TEXT NOT NULL,           -- argus.rules.replay.Forecast of that replay (state available)
    evaluation_ref TEXT,                   -- optional 18B evaluation record reference (IVR-...)
    case_ids_json TEXT NOT NULL,           -- limited scope: only runs of these cases may raise rule alerts
    subject_refs_json TEXT NOT NULL,       -- optional subject allowlist; [] = every subject of those runs
    max_alerts_per_day INTEGER NOT NULL CHECK (max_alerts_per_day >= 1)
);

CREATE TRIGGER rule_rollout_approvals_level BEFORE INSERT ON rule_rollout_approvals
WHEN NOT EXISTS (SELECT 1 FROM rule_approvals WHERE id = NEW.approval_id AND level = 'limited_rollout')
BEGIN
    SELECT RAISE(ABORT, 'rollout evidence belongs to a limited_rollout approval');
END;

-- One current (active or paused) activation per rule. Ended activations stay as history.
CREATE TABLE rule_activations (
    id TEXT PRIMARY KEY,
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    approval_id INTEGER NOT NULL REFERENCES rule_approvals(id),
    daily_ceiling INTEGER NOT NULL CHECK (daily_ceiling >= 1),  -- rule alerts per UTC day, <= approved maximum
    state TEXT NOT NULL CHECK (state IN ('active', 'paused', 'deactivated')),
    pause_reason TEXT,
    paused_at TEXT,
    paused_by TEXT REFERENCES users(id),   -- NULL on an automatic pause
    pauses INTEGER NOT NULL DEFAULT 0,     -- pause events so far (one operational warning per automatic pause)
    activated_by TEXT NOT NULL REFERENCES users(id),
    activated_at TEXT NOT NULL,
    rolled_back_from TEXT REFERENCES rule_activations(id),
    ended_at TEXT,
    ended_by TEXT REFERENCES users(id),
    end_reason TEXT,
    FOREIGN KEY (rule_id, revision) REFERENCES rule_revisions(rule_id, revision),
    CHECK ((state = 'deactivated') = (ended_at IS NOT NULL))
);
CREATE UNIQUE INDEX rule_activations_current ON rule_activations (rule_id) WHERE state <> 'deactivated';

CREATE TRIGGER rule_activations_need_rollout BEFORE INSERT ON rule_activations
WHEN NOT EXISTS (
    SELECT 1 FROM rule_approvals a JOIN rule_revisions r ON r.rule_id = a.rule_id AND r.revision = a.revision
    JOIN rule_rollout_approvals ra ON ra.approval_id = a.id
    WHERE a.id = NEW.approval_id AND a.rule_id = NEW.rule_id AND a.revision = NEW.revision
      AND a.revision_hash = r.content_hash AND a.level = 'limited_rollout' AND a.revoked_at IS NULL
      AND NEW.daily_ceiling <= ra.max_alerts_per_day)
BEGIN
    SELECT RAISE(ABORT, 'activation needs a live limited_rollout approval and a ceiling within it');
END;

-- Deployment-wide pause of every rule publisher (single row).
CREATE TABLE rollout_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    paused INTEGER NOT NULL CHECK (paused IN (0, 1)),
    reason TEXT,
    changed_by TEXT REFERENCES users(id),  -- NULL: automatic (global ceiling)
    changed_at TEXT,
    pauses INTEGER NOT NULL DEFAULT 0
);
INSERT INTO rollout_control (id, paused, pauses) VALUES (1, 0, 0);

-- Outcomes of active and paused revisions per UTC evaluation day: created alerts and suppressed matches by reason.
-- Bounded by rules x days x outcomes; nothing per match is kept.
CREATE TABLE rule_rollout_days (
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    day TEXT NOT NULL,
    outcome TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (count >= 0),
    PRIMARY KEY (rule_id, revision, day, outcome)
);

-- One row per evaluated (revision, job): a resumed job is not evaluated twice.
CREATE TABLE rule_rollout_jobs (
    rule_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    state TEXT NOT NULL,                   -- evaluated | inputs_unavailable
    reason TEXT,
    created INTEGER NOT NULL DEFAULT 0,
    suppressed INTEGER NOT NULL DEFAULT 0,
    evaluated_at TEXT NOT NULL,
    PRIMARY KEY (rule_id, revision, job_id)
);

-- Operational warnings (pause events and similar). dedup_key makes each event warn exactly once.
CREATE TABLE operational_warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL,
    rule_id TEXT,
    revision INTEGER,
    activation_id TEXT REFERENCES rule_activations(id),
    detail_json TEXT NOT NULL,             -- counts and ceilings only
    created_at TEXT NOT NULL,
    acknowledged_at TEXT,
    acknowledged_by TEXT REFERENCES users(id)
);

-- Rule alerts keep the opaque output references of their match (EventRefs stay empty: rules read stored outputs).
ALTER TABLE alerts ADD COLUMN output_refs_json TEXT;
CREATE INDEX alerts_rule_day ON alerts (rule_ref, created_at) WHERE rule_ref IS NOT NULL;

-- Publication guard in the database, now that rollout exists: an alert naming a rule must be a production alert of
-- a revision with a live limited_rollout approval and an active (not paused) activation of that approval, while
-- rule publication is not globally paused and the activation's daily ceiling is not reached. The global ceiling is
-- a deployment setting and is enforced in code (argus.rules.guard).
DROP TRIGGER alerts_rule_requires_rollout;
CREATE TRIGGER alerts_rule_requires_rollout BEFORE INSERT ON alerts
WHEN NEW.rule_ref IS NOT NULL AND (NEW.mode <> 'production'
    OR (SELECT paused FROM rollout_control WHERE id = 1) <> 0
    OR NOT EXISTS (
    SELECT 1 FROM rule_approvals a JOIN rule_revisions r ON r.rule_id = a.rule_id AND r.revision = a.revision
    JOIN rule_activations act ON act.approval_id = a.id AND act.state = 'active'
    WHERE NEW.rule_ref = r.rule_id || '@' || r.revision AND a.revision_hash = r.content_hash
      AND a.level = 'limited_rollout' AND a.revoked_at IS NULL
      AND (SELECT count(*) FROM alerts x WHERE x.rule_ref = NEW.rule_ref
           AND substr(x.created_at, 1, 10) = substr(NEW.created_at, 1, 10)) < act.daily_ceiling))
BEGIN
    SELECT RAISE(ABORT, 'rule_not_approved_for_rollout');
END;

-- Activation, pause and resume are deployment-level detection controls.
INSERT INTO role_permissions (role, permission) VALUES
    ('approver', 'rules.rollout'),
    ('analyst', 'rules.pause'), ('approver', 'rules.pause'), ('admin', 'rules.pause');
