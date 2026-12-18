-- Workspace preferences (02C): per-user dashboard layout, theme, saved filtered views and bookmarks.
-- Only UI choices, object ids, filter values and time windows are stored; never record content or event payloads.
-- A view or bookmark is private to its owner. Every restore and open rechecks case membership server-side.

CREATE TABLE workspace_prefs (
    user_id TEXT PRIMARY KEY REFERENCES users(id),
    layout_json TEXT NOT NULL,              -- ordered widget ids
    theme TEXT NOT NULL,                    -- system | light | dark | high_contrast
    active_views_json TEXT NOT NULL,        -- {list: view_id}: views reapplied (after a recheck) on reopening
    updated_at TEXT NOT NULL
);

CREATE TABLE workspace_views (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    list TEXT NOT NULL,                     -- alerts | findings | investigations | selections
    filters_json TEXT NOT NULL,             -- filter values and ids only
    created_at TEXT NOT NULL
);
CREATE INDEX workspace_views_user ON workspace_views (user_id, created_at);

CREATE TABLE workspace_bookmarks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,                     -- investigation | finding | alert | window
    target_id TEXT NOT NULL,                -- job, finding or alert id (window: the job id)
    subject_ref TEXT,                       -- window only: an approved subject of the run, or NULL
    start_at TEXT,                          -- window only: UTC half-open [start_at, end_at)
    end_at TEXT,
    label TEXT NOT NULL CHECK (length(trim(label)) > 0),
    created_at TEXT NOT NULL,
    CHECK ((kind = 'window') = (start_at IS NOT NULL AND end_at IS NOT NULL)),
    CHECK (end_at IS NULL OR end_at > start_at)
);
CREATE INDEX workspace_bookmarks_user ON workspace_bookmarks (user_id, created_at);
