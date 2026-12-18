-- Temporary hierarchical summaries (09B): session, daily, monthly and window roll-ups of one approved subject of a
-- job (counts, coverage codes, analytics labels, window and event references; never record content). Temporary:
-- rows expire with the job's checkpoints (same retention; deleted once the job has none left) and are deleted
-- whenever a new attempt of the job starts running (its scratch is recreated). A summary outlives this only when an
-- analyst retains it: the copy goes to retained_evidence with its sha256.

CREATE TABLE summaries (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    summary_id TEXT NOT NULL,
    level TEXT NOT NULL,                   -- session | daily | monthly | window
    subject_ref TEXT NOT NULL,             -- approved subject id of the run
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    record_json TEXT NOT NULL,             -- argus.correlation.summaries.Summary
    computed_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, summary_id)
);
CREATE INDEX summaries_subject ON summaries (job_id, subject_ref, level, period_start);

CREATE TRIGGER summaries_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM summaries WHERE job_id = OLD.job_id;
END;

CREATE TRIGGER summaries_expire_with_attempt AFTER UPDATE OF state ON jobs
WHEN NEW.state = 'running' AND OLD.state <> 'running'
BEGIN
    DELETE FROM summaries WHERE job_id = NEW.id;
END;
