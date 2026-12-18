-- Background worker (01D): single active worker lease, job kind and cancellation, measured progress,
-- durable usage counters and window metadata. Counts and codes only: never payloads or query text.

-- Exactly one row. Holding it (instance_id set) is the right to claim, run and recover jobs.
CREATE TABLE worker_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instance_id TEXT,                      -- uuid per worker process start; NULL when released
    acquired_at TEXT,
    heartbeat_at TEXT,
    lease_expires_at TEXT
);
INSERT INTO worker_lease (id) VALUES (1);

ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'investigation';   -- selects the runner
ALTER TABLE jobs ADD COLUMN cancel_requested_at TEXT;
ALTER TABLE jobs ADD COLUMN error_code TEXT;                              -- machine code for paused/failed
ALTER TABLE jobs ADD COLUMN windows_committed INTEGER NOT NULL DEFAULT 0; -- measured, updated with checkpoints
ALTER TABLE jobs ADD COLUMN windows_total INTEGER;                        -- NULL = unknown (never estimated)
ALTER TABLE jobs ADD COLUMN last_started_at TEXT;

-- Scratch lives at <scratch_dir>/<run_id>; one run per job keeps cleanup from touching another job's files.
CREATE UNIQUE INDEX jobs_run_id ON jobs (run_id);
CREATE INDEX jobs_state ON jobs (state, created_at);

-- Result metadata of a committed window (counts only).
ALTER TABLE checkpoints ADD COLUMN meta_json TEXT;

-- Spent budget per job. Survives retries and resumes so a spent budget is never reset.
CREATE TABLE job_usage (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (job_id, name)
);
