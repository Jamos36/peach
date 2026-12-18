-- Timeline annotations (10B): analyst notes on a time point or window of a run, case-scoped and durable for the
-- life of the case. A note is the analyst's own text about a period; it references no record content, never
-- changes checkpoints, analytics, candidates, findings or evidence, and is shown as its own layer.

CREATE TABLE annotations (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),
    subject_ref TEXT,                       -- an approved subject of the run; NULL: the whole run
    source_id TEXT,                         -- a source of the run; NULL: all sources
    start_at TEXT NOT NULL,                 -- UTC, inside the run interval
    end_at TEXT,                            -- NULL: a time point; else the half-open window [start_at, end_at)
    text TEXT NOT NULL CHECK (length(trim(text)) > 0),
    author TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    CHECK (end_at IS NULL OR end_at > start_at)
);
CREATE INDEX annotations_job ON annotations (job_id, start_at);
