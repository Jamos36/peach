-- Login throttling (security review M-3). One row per throttled key: a SHA-256 of "user:<username>" or
-- "client:<address>" (typed usernames can be mistyped passwords, so they are not stored in clear).
-- failures counts consecutive failures; locked_until is set once failures reach the limit and doubles per further
-- failure up to a cap. Rows expire (and are purged) a lockout-cap after the last failure or lock.
CREATE TABLE login_throttle (
    key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    locked_until TEXT,
    expires_at TEXT NOT NULL
);
