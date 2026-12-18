-- Optional peer context (06C): job-scoped like 0006/0008 (peer ids of the same run, distances, medians, labels;
-- never events). Stored beside the individual deviations, never in them. Expire with the job's checkpoints.

ALTER TABLE analytics_runs ADD COLUMN peer_sets INTEGER NOT NULL DEFAULT 0;
ALTER TABLE analytics_runs ADD COLUMN peer_comparisons INTEGER NOT NULL DEFAULT 0;
ALTER TABLE analytics_runs ADD COLUMN peers_reason TEXT;  -- exception type name when peer context failed

CREATE TABLE analytics_peer_sets (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    eligibility TEXT NOT NULL,             -- eligible | limited | ineligible
    record_json TEXT NOT NULL,             -- argus.analytics.PeerSet
    expires_at TEXT
);
CREATE INDEX analytics_peer_sets_job ON analytics_peer_sets (job_id, subject_ref);

CREATE TABLE analytics_peer_comparisons (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    day TEXT NOT NULL,                     -- UTC day start, canonical text
    feature TEXT NOT NULL,
    key TEXT,
    label TEXT NOT NULL,
    record_json TEXT NOT NULL,             -- argus.analytics.PeerComparison
    expires_at TEXT
);
CREATE INDEX analytics_peer_comparisons_job ON analytics_peer_comparisons (job_id, subject_ref, day, feature);

CREATE TRIGGER analytics_peers_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM analytics_peer_sets WHERE job_id = OLD.job_id;
    DELETE FROM analytics_peer_comparisons WHERE job_id = OLD.job_id;
    UPDATE analytics_runs SET peer_sets = 0, peer_comparisons = 0 WHERE job_id = OLD.job_id;
END;
