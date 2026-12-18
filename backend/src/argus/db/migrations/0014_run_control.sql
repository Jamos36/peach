-- Run control (05C): analyst pause requests, budget revisions and per-subject window coverage.
-- Counts, states and codes only: never events, payloads or query text.

-- Set by an analyst for a running job; the worker observes it between windows (like cancel_requested_at) and
-- pauses at its last committed window. Cleared when the job is claimed again.
ALTER TABLE jobs ADD COLUMN pause_requested_at TEXT;

-- Budget revisions of a job. The frozen RunPlan (and its config_hash) never changes; the worker applies the
-- latest revision's budgets at its next start. Spent counters (job_usage) are never reset by a revision.
CREATE TABLE budget_revisions (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    budgets_json TEXT NOT NULL,            -- argus.contracts.Budgets, the full effective budgets
    actor TEXT NOT NULL,                   -- user id
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, revision)
);

-- Per-subject coverage of a committed window, written atomically with its checkpoint and deleted with it
-- (uncommit, retention purge, job deletion). events is null unless the subject's state is examined.
CREATE TABLE checkpoint_subjects (
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    state TEXT NOT NULL,                   -- CoverageState value
    events INTEGER,
    reason TEXT,                           -- coverage reason code
    PRIMARY KEY (job_id, source_id, window_start, subject_ref),
    FOREIGN KEY (job_id, source_id, window_start) REFERENCES checkpoints (job_id, source_id, window_start)
        ON DELETE CASCADE
);
CREATE INDEX checkpoint_subjects_subject ON checkpoint_subjects (job_id, subject_ref);
