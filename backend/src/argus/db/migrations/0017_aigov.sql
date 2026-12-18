-- AI governance review (12B). aigov_reviews: the latest argus.aigov.AIReview of a job with the reference and source
-- read status, job-scoped: evidence states, catalog ids, the artifact identifiers the records named (model, version,
-- hash, route), event references and counts; never raw rows, command lines or other record text. Events are read
-- live within the frozen scope and never stored. Rows expire with the job's checkpoints (deleted once the job has
-- none left).
--
-- aigov_explanations: analyst annotations on a subject x model summary of a case (for example approved local
-- development, with the approval reference). They sit beside the evidence and never change an evidence state.
-- Durable like findings (expires_at from the site's "findings" retention, NULL when none is set).

CREATE TABLE aigov_reviews (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    record_json TEXT NOT NULL,             -- argus.api.aigov_routes.StoredReview
    computed_by TEXT NOT NULL REFERENCES users(id),
    computed_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TRIGGER aigov_expire_with_checkpoints AFTER DELETE ON checkpoints
WHEN NOT EXISTS (SELECT 1 FROM checkpoints WHERE job_id = OLD.job_id)
BEGIN
    DELETE FROM aigov_reviews WHERE job_id = OLD.job_id;
END;

CREATE TABLE aigov_explanations (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT NOT NULL REFERENCES jobs(id),  -- the review the explanation was recorded on
    subject_id TEXT NOT NULL,
    model_key TEXT NOT NULL,               -- catalog id, or a digest of the artifact as the records named it
    model_json TEXT NOT NULL,              -- argus.aigov.ModelRef
    kind TEXT NOT NULL CHECK (kind IN ('approved_local_development', 'approved_exception', 'other')),
    reference TEXT NOT NULL CHECK (length(trim(reference)) > 0),
    note TEXT,
    author TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX aigov_explanations_case ON aigov_explanations (case_id, subject_id, model_key);
