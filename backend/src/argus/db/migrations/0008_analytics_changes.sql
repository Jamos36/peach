-- Change points and context (06B): job-scoped like 0006 (numbers, dates, labels and authority references; never
-- events). Expire with the job's checkpoints.

ALTER TABLE analytics_runs ADD COLUMN change_points INTEGER NOT NULL DEFAULT 0;

CREATE TABLE analytics_changes (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    day TEXT NOT NULL,                     -- UTC day start of the after window, canonical text
    feature TEXT NOT NULL,
    key TEXT,
    hint TEXT NOT NULL,
    record_json TEXT NOT NULL,             -- argus.analytics.ChangePoint
    expires_at TEXT
);
CREATE INDEX analytics_changes_job ON analytics_changes (job_id, subject_ref, day, feature);

CREATE TABLE analytics_context (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                    -- access_change | telemetry_change | workload
    source_id TEXT,                        -- null: not source-specific
    subject_ref TEXT,                      -- null: not subject-specific
    at TEXT NOT NULL,
    record_json TEXT NOT NULL,             -- argus.analytics.ContextEntry
    expires_at TEXT
);
CREATE INDEX analytics_context_job ON analytics_context (job_id, at);

CREATE TRIGGER analytics_changes_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM analytics_changes WHERE job_id = OLD.job_id;
    DELETE FROM analytics_context WHERE job_id = OLD.job_id;
    UPDATE analytics_runs SET change_points = 0 WHERE job_id = OLD.job_id;
END;
