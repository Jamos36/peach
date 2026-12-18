-- Subject selections (05B): how a set of opaque authorized subject ids was chosen for a case, as an approval and
-- audit artifact (method, counts, duplicates removed, exclusions with reasons, seed, as-of date, filters and the
-- resulting ids). No events, no roster rows beyond the opaque ids the selection itself names. Kept like scopes
-- (authorization records, no expires_at).

CREATE TABLE selections (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    method TEXT NOT NULL,                  -- pasted | csv | random_sample | template | existing_case | external_alert
    origin TEXT NOT NULL,                  -- analyst | external
    record_json TEXT NOT NULL,             -- argus.cases.selection.SelectionRecord
    scope_id TEXT REFERENCES scopes(id),   -- scope requested for this selection, if any
    job_id TEXT REFERENCES jobs(id),       -- run launched from this selection, if any
    launch_key TEXT,                       -- Idempotency-Key of that launch
    integration_id TEXT,                   -- external alerts only
    external_alert_id TEXT,
    created_by TEXT REFERENCES users(id),  -- NULL for external alerts
    created_at TEXT NOT NULL,
    UNIQUE (integration_id, external_alert_id)
);
CREATE INDEX selections_case ON selections (case_id, created_at);

-- Reusable selection parameters. Random-sample templates hold no subject data and are visible to every
-- analyst; list templates hold opaque ids and belong to one case (members only).
CREATE TABLE selection_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    method TEXT NOT NULL,                  -- random_sample | pasted
    params_json TEXT NOT NULL,
    case_id TEXT REFERENCES cases(id),     -- required for list templates, NULL for random-sample ones
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    CHECK (method = 'random_sample' OR case_id IS NOT NULL)
);
