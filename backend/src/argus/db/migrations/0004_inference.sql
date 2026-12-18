-- Model provider connection tests (07A): last capability probe per provider. Outcome, a machine code, a fixed safe
-- message and measured counts only: never prompts, model output, response bodies, endpoint URLs or secrets.

CREATE TABLE model_provider_tests (
    provider_id TEXT PRIMARY KEY REFERENCES model_providers(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL CHECK (outcome IN ('connected', 'failed', 'unavailable')),
    code TEXT,
    message TEXT,
    detail_json TEXT NOT NULL,   -- latency_ms, models_listed, missing_models (configured names), structured_output
    tested_at TEXT NOT NULL
);
