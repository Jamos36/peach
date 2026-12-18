-- Manual alerts (15A): analyst-raised from selected evidence of a run or from a kept finding. References only
-- (EventRefs, finding id and version, period, subject token) plus the analyst's reason and notes; never record
-- content. Test-mode alerts are local drafts; production mode needs the owner-authorized deployment setting
-- (Settings.alerts_production_enabled, off by default), a non-test run and the analyst's explicit choice.
-- Rule-raised alerts arrive with 15B (rule_ref); a manual alert has rule_ref NULL.

CREATE TABLE alerts (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),
    finding_id TEXT,                       -- finding the alert was raised from (with its version), if any
    finding_version INTEGER,
    author TEXT NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    subject_ref TEXT,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    evidence_json TEXT NOT NULL,           -- JSON list of argus.contracts.EventRef
    rule_ref TEXT,                         -- NULL: manual alert
    mode TEXT NOT NULL CHECK (mode IN ('test', 'production')),
    status TEXT NOT NULL CHECK (status IN ('draft', 'open', 'in_review', 'closed_valid', 'closed_benign',
                                           'closed_insufficient_evidence')),
    assignee TEXT REFERENCES users(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    CHECK (mode = 'production' OR status <> 'open'),
    CHECK (mode = 'test' OR status <> 'draft')
);
CREATE INDEX alerts_case ON alerts (case_id);

CREATE TABLE alert_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id TEXT NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    author TEXT NOT NULL REFERENCES users(id),
    text TEXT NOT NULL CHECK (length(trim(text)) > 0),
    created_at TEXT NOT NULL
);
CREATE INDEX alert_notes_alert ON alert_notes (alert_id);

-- Analysts raise and see alerts of their cases; alert reviewers (alerts.read, alerts.review from 0001) assign,
-- annotate and change review status.
INSERT INTO role_permissions (role, permission) VALUES ('analyst', 'alerts.create'), ('analyst', 'alerts.read');
