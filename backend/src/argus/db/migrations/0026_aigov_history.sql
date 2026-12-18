-- AI governance history (12C). Optional module data: the tables stay when the module is disabled, so saved
-- findings and case records that mention them keep their text; only the AI-specific endpoints stop answering.
--
-- aigov_exceptions: approved policy exceptions for a subject x model of a case, with effective dates, the analyst
-- who requested and the different person (approver, D-013) who decided. Shown beside the evidence across time,
-- expired ones labelled; they never change an evidence state. Durable like findings (expires_at from the site's
-- "findings" retention, NULL when none is set).
--
-- aigov_catalog_snapshots: each distinct approved model catalog content a review loaded (operator reference data:
-- catalog ids, model names, versions, hashes, repositories, licenses, approval status as written; no per-person
-- data). Consecutive snapshots give provenance changes, shown as dated context only.

CREATE TABLE aigov_exceptions (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),  -- the review the request was made on
    subject_id TEXT NOT NULL,
    model_key TEXT NOT NULL,               -- as aigov_explanations.model_key
    model_json TEXT NOT NULL,              -- argus.aigov.ModelRef
    reference TEXT NOT NULL CHECK (length(trim(reference)) > 0),  -- policy exception / approval reference
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    effective_from TEXT NOT NULL,
    effective_to TEXT,                     -- NULL: no end stated
    state TEXT NOT NULL CHECK (state IN ('requested', 'approved', 'refused', 'withdrawn')),
    requested_by TEXT NOT NULL REFERENCES users(id),
    requested_at TEXT NOT NULL,
    decided_by TEXT REFERENCES users(id),
    decided_at TEXT,
    decision_note TEXT,
    expires_at TEXT,
    CHECK (effective_to IS NULL OR effective_to > effective_from),
    CHECK (decided_by IS NULL OR decided_by <> requested_by)
);
CREATE INDEX aigov_exceptions_case ON aigov_exceptions (case_id, subject_id, model_key);
CREATE INDEX aigov_exceptions_pending ON aigov_exceptions (state, requested_at);

CREATE TRIGGER aigov_exceptions_decided_once BEFORE UPDATE ON aigov_exceptions
WHEN OLD.state <> 'requested'
BEGIN
    SELECT RAISE(ABORT, 'exception already decided');
END;

CREATE TABLE aigov_catalog_snapshots (
    digest TEXT PRIMARY KEY,               -- sha256 of version and entries
    version TEXT NOT NULL,                 -- the configured catalog_version label
    entries_json TEXT NOT NULL,            -- argus.aigov.ModelCatalog (version and entries)
    first_loaded_at TEXT NOT NULL,         -- when a review first loaded this content (not an effective date)
    last_loaded_at TEXT NOT NULL
);
CREATE INDEX aigov_catalog_snapshots_order ON aigov_catalog_snapshots (first_loaded_at);

INSERT INTO role_permissions (role, permission) VALUES ('approver', 'aigov.exceptions.approve');
