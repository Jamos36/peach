-- AI discovery (08A). Model reviews of candidate windows are temporary: job-scoped, expiring with the run's
-- checkpoints like the deviations they were computed from (0006). They hold the validated draft (model-written
-- claims citing event references, uncertainty, alternatives, missing evidence) or a machine code; never events.
-- Analyst-selected findings use the existing findings table (0001): event references and metadata only.

CREATE TABLE discovery_reviews (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    state TEXT NOT NULL,                   -- complete | failed | unavailable
    reason TEXT,                           -- machine code only
    review_json TEXT NOT NULL,             -- argus.discovery.review.Review
    reviewed_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, candidate_id)
);

CREATE TRIGGER discovery_reviews_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM discovery_reviews WHERE job_id = OLD.job_id;
END;

CREATE INDEX findings_case ON findings (case_id, id, version);
