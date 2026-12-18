-- Finding challenge and verification (08C). An append-only log per finding of independent challenges (deterministic
-- verification and the separate model session), analyst claim decisions (accept / remove / unresolved / correct with
-- a reason), rejections and bounded deeper-context requests. Each entry names the finding version it was made on and
-- the version it produced. Records hold event references, verdict codes, counts and dates, analyst reasons and the
-- challenger's validated text (like discovery reviews); never record content. They live as long as the finding:
-- deleted once no version of the finding remains (retention purge or deletion).

CREATE TABLE finding_challenges (
    id TEXT PRIMARY KEY,
    finding_id TEXT NOT NULL,
    seq INTEGER NOT NULL,                  -- order within the finding
    kind TEXT NOT NULL CHECK (kind IN ('challenge', 'deepen', 'decision', 'reject')),
    base_version INTEGER NOT NULL,
    result_version INTEGER,                -- NULL: nothing changed
    record_json TEXT NOT NULL,             -- argus.discovery.challenge.ChallengeRecord
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    UNIQUE (finding_id, seq)
);

CREATE TRIGGER finding_challenges_expire_with_finding AFTER DELETE ON findings
WHEN NOT EXISTS (SELECT 1 FROM findings WHERE id = OLD.id)
BEGIN
    DELETE FROM finding_challenges WHERE finding_id = OLD.id;
END;
