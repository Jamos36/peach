-- Historical correlation summaries (09A): job-scoped results of context expansion around an anchor (counts, event
-- references, times, salted key digests, link metadata and configured text; never record content). Events are read
-- live within the frozen scope and never stored. Rows expire with the job's checkpoints (same retention, and are
-- deleted once the job has none left).

CREATE TABLE correlation_summaries (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    summary_key TEXT NOT NULL,             -- hash of anchor, window, co-occurrence flag and configuration
    anchor_kind TEXT NOT NULL,             -- event | candidate | finding
    record_json TEXT NOT NULL,             -- argus.correlation.Correlation
    computed_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, summary_key)
);

CREATE TRIGGER correlation_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM correlation_summaries WHERE job_id = OLD.job_id;
END;
