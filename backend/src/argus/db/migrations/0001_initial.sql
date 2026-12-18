-- Durable state: references, job status, expiring checkpoints, minimal audit, cases and selected findings.
-- No secrets (sources hold secret reference names only), no event payloads. Timestamps: UTC ISO-8601 text.

CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE roles (name TEXT PRIMARY KEY);

CREATE TABLE role_permissions (
    role TEXT NOT NULL REFERENCES roles(name),
    permission TEXT NOT NULL,
    PRIMARY KEY (role, permission)
);

CREATE TABLE user_roles (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL REFERENCES roles(name),
    PRIMARY KEY (user_id, role)
);

-- Administration, investigation, alert review and production approval stay distinct.
INSERT INTO roles (name) VALUES ('admin'), ('analyst'), ('alert_reviewer'), ('approver');
INSERT INTO role_permissions (role, permission) VALUES
    ('admin', 'admin.users'), ('admin', 'admin.sources'), ('admin', 'admin.settings'),
    ('analyst', 'cases.read'), ('analyst', 'cases.write'),
    ('analyst', 'investigations.read'), ('analyst', 'investigations.write'),
    ('analyst', 'evidence.read'), ('analyst', 'exports.read'),
    ('alert_reviewer', 'alerts.read'), ('alert_reviewer', 'alerts.review'),
    ('approver', 'production.approve');

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,           -- sha256 of the opaque token; the token itself is never stored
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE cases (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    owner_id TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);

CREATE TABLE case_members (
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (case_id, user_id)
);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    run_id TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    plan_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    reason TEXT,
    created_by TEXT NOT NULL REFERENCES users(id),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    lease_owner TEXT,                      -- worker lease (01D)
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (created_by, idempotency_key)
);
CREATE INDEX jobs_case ON jobs (case_id);

CREATE TABLE checkpoints (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    cursor TEXT,
    committed_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (job_id, source_id, window_start)
);

CREATE TABLE audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT,
    object_id TEXT,
    outcome TEXT NOT NULL
);

-- Site-set retention per object type. No rows by default: retention periods are a site decision.
CREATE TABLE retention_policies (
    object_type TEXT PRIMARY KEY,
    days INTEGER NOT NULL CHECK (days > 0)
);

CREATE TABLE findings (
    id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    case_id TEXT NOT NULL REFERENCES cases(id),
    job_id TEXT REFERENCES jobs(id),
    body_json TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (id, version)
);

CREATE TABLE retained_evidence (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    ref_json TEXT NOT NULL,
    retained_by TEXT NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL,
    retained_at TEXT NOT NULL,
    expires_at TEXT,
    sha256 TEXT
);

CREATE TABLE exports (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    created_by TEXT NOT NULL REFERENCES users(id),
    format TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE sources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    config_json TEXT NOT NULL,
    secret_ref TEXT,                       -- mounted secret file name, resolved at use time
    read_only INTEGER NOT NULL CHECK (read_only = 1),
    updated_at TEXT NOT NULL
);
