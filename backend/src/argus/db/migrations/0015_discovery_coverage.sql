-- Coverage policies, bounded exploration and sequence mining (08B). Job-scoped records of what was decided and
-- counted: the resolved coverage policy and its parameters, the exploration sample (sampled windows, seed, strata
-- and denominators) and sequence-mining results (action tokens, support counts, days and event references only;
-- never record content). Temporary: rows expire with the job's checkpoints (same retention, and are deleted once
-- the job has none left). Model reviews of exploration windows use discovery_reviews (0009).

CREATE TABLE discovery_coverage (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                    -- policy | exploration | sequences
    record_json TEXT NOT NULL,             -- argus.discovery.coverage / exploration / sequences contracts
    recorded_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, kind)
);

CREATE TRIGGER discovery_coverage_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM discovery_coverage WHERE job_id = OLD.job_id;
END;
