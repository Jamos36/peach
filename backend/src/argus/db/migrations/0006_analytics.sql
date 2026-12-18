-- Baseline deviations (06A): job-scoped summaries of per-day feature values (counts, ratios, medians, labels;
-- never events or record content). Computed inside the job from scratch features, which expire with scratch;
-- these rows expire with the job's checkpoints (same retention, and deleted once a job has none left).

CREATE TABLE analytics_runs (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    status TEXT NOT NULL,                  -- stored | config_unset | failed | expired
    reason TEXT,                           -- machine code or exception type name only
    config_json TEXT,                      -- lookback, min_support, comparison, family mapping version
    deviations INTEGER NOT NULL DEFAULT 0,
    computed_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE analytics_deviations (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    day TEXT NOT NULL,                     -- UTC day start, canonical text
    feature TEXT NOT NULL,
    key TEXT,
    label TEXT NOT NULL,
    robust_z REAL,
    record_json TEXT NOT NULL,             -- argus.analytics.Deviation
    expires_at TEXT
);
CREATE INDEX analytics_deviations_job ON analytics_deviations (job_id, subject_ref, day, feature);

CREATE TRIGGER analytics_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM analytics_deviations WHERE job_id = OLD.job_id;
    UPDATE analytics_runs SET status = 'expired', deviations = 0 WHERE job_id = OLD.job_id;
END;
