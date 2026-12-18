-- Approved investigation scopes (05A). A scope ties a case to opaque authorized subject ids, allowed source ids
-- and an allowed UTC half-open interval, with a purpose. An analyst requests it; a different principal holding
-- scopes.approve approves it. Approved scopes are immutable and stop authorizing anything after valid_until.
-- Runs reference a scope by id (RunPlan.scope_ref) and are re-checked against it before any source query.
-- Rows are kept as authorization records (no expires_at: they are not purged with temporary data).

CREATE TABLE scopes (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    subject_ids_json TEXT NOT NULL,        -- JSON list of opaque authorized subject ids
    source_ids_json TEXT NOT NULL,         -- JSON list of allowed source ids
    interval_start TEXT NOT NULL,          -- allowed bounds [start, end), canonical UTC text
    interval_end TEXT NOT NULL,
    purpose TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES users(id),
    requested_at TEXT NOT NULL,
    valid_until TEXT NOT NULL,             -- the scope authorizes nothing at or after this instant
    approved_by TEXT REFERENCES users(id), -- NULL while pending; never the requester
    approved_at TEXT,
    CHECK (approved_by IS NULL OR approved_by <> requested_by)
);
CREATE INDEX scopes_case ON scopes (case_id);

INSERT INTO role_permissions (role, permission) VALUES ('approver', 'scopes.approve');
