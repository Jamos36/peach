-- 21B: account management (admin) and source status for admins.
-- disabled_at: set while an account is disabled (login refused, sessions revoked). must_change_password: set by an
-- admin password reset; the account may only change its password until it does.
ALTER TABLE users ADD COLUMN disabled_at TEXT;
ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0;

-- Source status (ids, kinds, names, contact state) for every role that reads investigations, and for admins, who
-- see it without investigations (the affected-investigations list needs investigations.read).
INSERT INTO role_permissions (role, permission)
    SELECT DISTINCT role, 'sources.read' FROM role_permissions WHERE permission = 'investigations.read';
INSERT OR IGNORE INTO role_permissions (role, permission) VALUES ('admin', 'sources.read');
