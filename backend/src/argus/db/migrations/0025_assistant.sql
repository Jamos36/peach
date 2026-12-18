-- Assistant plan proposals (16A): temporary, per user, expiring. Only the typed plan (ids, interval, modules,
-- budgets, retention, test flag), its hash and the policy outcome are kept; never the analyst's request text,
-- a chat transcript, model output beyond the validated plan, or record content.
-- A proposal launches at most one run (job_id) and only with its launch token (stored as a hash) and the exact
-- plan hash. Rows are purged once expired.

CREATE TABLE assistant_proposals (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    outcome TEXT NOT NULL,                  -- in_scope | scope_change
    proposal_json TEXT NOT NULL,            -- the PlanProposal shown to the analyst (ids and counts only)
    plan_hash TEXT NOT NULL,                -- config hash of the proposed plan
    token_hash TEXT,                        -- sha256 of the launch token (in_scope only)
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    job_id TEXT REFERENCES jobs(id),        -- set once launched
    launch_key TEXT,                        -- Idempotency-Key of that launch
    scope_id TEXT REFERENCES scopes(id)     -- set once a scope change was requested
);
CREATE INDEX assistant_proposals_expiry ON assistant_proposals (expires_at);
