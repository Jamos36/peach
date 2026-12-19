-- Sentinel M1: an authorization claims its request ('authorizing') before the source read, so a concurrent
-- refusal, withdrawal or second authorization finds it taken. SQLite cannot alter a CHECK constraint: rebuild the
-- table (no foreign keys point at it) and recreate its indexes.
CREATE TABLE preservation_requests_new (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),
    ref_json TEXT NOT NULL,                -- argus.contracts.EventRef
    ref_key TEXT NOT NULL,                 -- canonical EventRef, for duplicate checks
    finding_id TEXT,                       -- a finding or alert of the case citing the reference
    alert_id TEXT,
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    requested_by TEXT NOT NULL REFERENCES users(id),
    requested_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'authorizing', 'preserved', 'refused', 'failed', 'withdrawn')),
    decided_by TEXT REFERENCES users(id),  -- while 'authorizing': the approver holding the claim
    decided_at TEXT,                       -- while 'authorizing': when the claim was taken
    decision_note TEXT,
    failure_code TEXT,
    evidence_id TEXT                       -- retained_evidence row written on authorization
);
INSERT INTO preservation_requests_new SELECT id, case_id, job_id, ref_json, ref_key, finding_id, alert_id, reason,
    requested_by, requested_at, state, decided_by, decided_at, decision_note, failure_code, evidence_id
    FROM preservation_requests;
DROP TABLE preservation_requests;
ALTER TABLE preservation_requests_new RENAME TO preservation_requests;
CREATE INDEX preservation_requests_case ON preservation_requests (case_id, requested_at);
CREATE INDEX preservation_requests_state ON preservation_requests (state, requested_at);
