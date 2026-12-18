-- Reconciliation (09C): why a planned window was not committed. Written by the pipeline runners when a window
-- is left by a per-source budget (cause 'budget', code = the budget name) or fails at the source (cause
-- 'failed', code = payload-free failure code). The latest attempt's record for a window replaces earlier ones;
-- a record whose window was later committed is ignored by readers. Codes only: never events, payloads or query
-- text. Deleted with the job.
CREATE TABLE window_gaps (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    cause TEXT NOT NULL CHECK (cause IN ('budget', 'failed')),
    code TEXT,
    attempt INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (job_id, source_id, window_start)
);
