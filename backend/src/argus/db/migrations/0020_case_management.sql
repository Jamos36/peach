-- Case management (17A): one owner, members, outcome and audited reopening, dated append-only notes, and separately
-- authorized evidence preservation. Notes and history hold analyst text and metadata only, never record content.
-- A preserved excerpt is a bounded, secret-redacted copy of selected normalized fields of one referenced record,
-- written to retained_evidence only after an approver authorizes an analyst's request; never automatic.

ALTER TABLE cases ADD COLUMN outcome TEXT NOT NULL DEFAULT 'open'
    CHECK (outcome IN ('open', 'closed_substantiated', 'closed_unsubstantiated', 'closed_insufficient_evidence',
                       'closed_other'));
ALTER TABLE cases ADD COLUMN outcome_note TEXT;
ALTER TABLE cases ADD COLUMN outcome_by TEXT REFERENCES users(id);
ALTER TABLE cases ADD COLUMN outcome_at TEXT;

-- Owner, membership, outcome and reopen changes, in order. `detail` is the outcome or the analyst's reason.
CREATE TABLE case_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    actor TEXT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('created', 'member_added', 'member_removed', 'owner_changed', 'closed',
                                       'reopened')),
    subject_user TEXT REFERENCES users(id),  -- member or new owner the change concerns
    detail TEXT
);
CREATE INDEX case_history_case ON case_history (case_id, id);

-- Dated notes are immutable: a correction is a new note naming the note it corrects.
CREATE TABLE case_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    author TEXT NOT NULL REFERENCES users(id),
    text TEXT NOT NULL CHECK (length(trim(text)) > 0),
    corrects INTEGER REFERENCES case_notes(id),
    created_at TEXT NOT NULL
);
CREATE INDEX case_notes_case ON case_notes (case_id, id);

CREATE TRIGGER case_notes_immutable BEFORE UPDATE ON case_notes
BEGIN
    SELECT RAISE(ABORT, 'case notes are append-only');
END;

CREATE TRIGGER case_notes_append_only BEFORE DELETE ON case_notes
WHEN EXISTS (SELECT 1 FROM cases WHERE id = OLD.case_id)
BEGIN
    SELECT RAISE(ABORT, 'case notes are append-only');
END;

-- Two-step preservation: an analyst (case member) requests one reference with a reason; a different principal
-- holding evidence.preserve.authorize decides. Authorization reads the record again under the requester's case
-- access and run scope; a refused lookup leaves the request failed and nothing retained.
CREATE TABLE preservation_requests (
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
    state TEXT NOT NULL CHECK (state IN ('pending', 'preserved', 'refused', 'failed', 'withdrawn')),
    decided_by TEXT REFERENCES users(id),
    decided_at TEXT,
    decision_note TEXT,
    failure_code TEXT,
    evidence_id TEXT                       -- retained_evidence row written on authorization
);
CREATE INDEX preservation_requests_case ON preservation_requests (case_id, requested_at);
CREATE INDEX preservation_requests_state ON preservation_requests (state, requested_at);

ALTER TABLE retained_evidence ADD COLUMN authorized_by TEXT REFERENCES users(id);
ALTER TABLE retained_evidence ADD COLUMN request_id TEXT;

-- Case owners manage membership through cases.write; admins only reassign an owner (no case content);
-- preservation is requested by analysts and authorized by approvers (D-013: an approver holds no other role).
INSERT INTO role_permissions (role, permission) VALUES
    ('analyst', 'evidence.preserve.request'),
    ('approver', 'evidence.preserve.authorize'),
    ('admin', 'cases.assign_owner');
