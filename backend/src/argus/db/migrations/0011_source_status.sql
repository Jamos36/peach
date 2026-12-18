-- Source contact status (04D): per configured source, the last successful contact (a health test that passed, or
-- a source call that answered: aggregate, page, snapshot or retention floor) and the last failure (code and time).
-- Updated by connection tests and pipeline runs. Codes are payload-free machine codes; never messages, bodies,
-- queries or record values. A failing or disconnected source keeps its last success date.

CREATE TABLE source_status (
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    last_success_at TEXT,
    last_success_via TEXT,                 -- health_test | pipeline
    last_failure_at TEXT,
    last_failure_code TEXT,
    last_failure_via TEXT,                 -- health_test | pipeline
    updated_at TEXT NOT NULL
);
