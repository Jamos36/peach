-- Setup UI (02B): last connection test per source and stored model provider configuration.
-- Outcomes carry an error code and a fixed safe message only: never response bodies, payloads or secrets.

CREATE TABLE source_tests (
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL CHECK (outcome IN ('connected', 'failed', 'unavailable')),
    code TEXT,
    message TEXT,
    tested_at TEXT NOT NULL
);

-- Non-secret provider settings (07A implements the providers). Credentials are secret reference names only.
CREATE TABLE model_providers (
    id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
