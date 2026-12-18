-- Performance measurement (19A): per job attempt, stage timings and measured peaks. Fixed stage and peak names,
-- source ids, numbers and timestamps only: never events, payloads, query text or prompts. Deleted with the job.

-- One row per worker attempt of a job that ran under measurement. ended_at is NULL while the attempt runs (or if
-- the process stopped before the final flush; the last periodic flush is then the latest measured state).
CREATE TABLE job_perf_attempts (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    attempt INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    elapsed_seconds REAL NOT NULL,         -- measured wall time of the attempt (monotonic clock)
    rss_samples INTEGER NOT NULL,          -- number of process RSS samples taken (0: RSS unreadable here)
    PRIMARY KEY (job_id, attempt)
);

-- Measured peaks of an attempt (fixed names, see argus.perf.recorder.PEAKS). Absent row: not measured.
CREATE TABLE job_perf_peaks (
    job_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    name TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value >= 0),
    PRIMARY KEY (job_id, attempt, name),
    FOREIGN KEY (job_id, attempt) REFERENCES job_perf_attempts (job_id, attempt) ON DELETE CASCADE
);

-- Stage timings of an attempt per stage and source ('' = not per source). samples_json holds stored durations in
-- nanoseconds: every observation while count <= reservoir, else a uniform reservoir sample of `reservoir` values.
CREATE TABLE job_perf_stages (
    job_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    stage TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL CHECK (count >= 0),
    errors INTEGER NOT NULL CHECK (errors >= 0),
    total_ns INTEGER NOT NULL CHECK (total_ns >= 0),
    max_ns INTEGER NOT NULL CHECK (max_ns >= 0),
    rows INTEGER,                          -- NULL: the stage does not count rows
    bytes INTEGER,                         -- NULL: the stage does not count bytes
    reservoir INTEGER NOT NULL CHECK (reservoir > 0),
    samples_json TEXT NOT NULL,
    PRIMARY KEY (job_id, attempt, stage, source_id),
    FOREIGN KEY (job_id, attempt) REFERENCES job_perf_attempts (job_id, attempt) ON DELETE CASCADE
);
