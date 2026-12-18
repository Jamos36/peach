-- 21A-D1: per-window daily features, durable for the JOB (not the attempt). Written by the pipeline in the same
-- transaction as the window's checkpoint (a replayed window is never written twice) and deleted with it
-- (uncommit on a source change, retention purge, job deletion), so a resumed run analyzes the union of every
-- committed window across attempts. Counts, state codes and keys only, never events, resources, process names,
-- command lines or other record values (D-019): actions are `argus.inference.redact.category` values (record text
-- that is not a vocabulary token is counted under `other`); applications are keyed digests (HMAC-SHA256 under
-- the deployment key, bound to the job) that analytics matches against the approved command-family mapping
-- hashed the same way; without the key file they cannot be tested against guesses. expires_at copies the
-- checkpoint's expiry (cleanup view); purge happens through the checkpoint.

CREATE TABLE window_subject_days (
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    window_end TEXT NOT NULL,
    events INTEGER,                        -- null unless coverage_state is examined
    events_observed INTEGER,
    unique_resources INTEGER,              -- a count, never the resources
    mapping_versions_json TEXT NOT NULL,   -- sorted field-mapping versions (configuration labels)
    coverage_state TEXT NOT NULL,
    coverage_reason TEXT,
    examined_by TEXT,
    plan_reason TEXT,
    snapshot TEXT,
    expires_at TEXT,
    PRIMARY KEY (job_id, source_id, window_start, subject_ref),
    FOREIGN KEY (job_id, source_id, window_start) REFERENCES checkpoints (job_id, source_id, window_start)
        ON DELETE CASCADE
);

CREATE TABLE window_action_days (
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    action TEXT NOT NULL,                  -- categorical (D-019)
    events INTEGER NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, source_id, window_start, subject_ref, action),
    FOREIGN KEY (job_id, source_id, window_start) REFERENCES checkpoints (job_id, source_id, window_start)
        ON DELETE CASCADE
);

CREATE TABLE window_process_days (
    job_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    application_key TEXT NOT NULL,         -- keyed digest of the normalized executable base name, never the name
    events INTEGER NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, source_id, window_start, subject_ref, application_key),
    FOREIGN KEY (job_id, source_id, window_start) REFERENCES checkpoints (job_id, source_id, window_start)
        ON DELETE CASCADE
);
