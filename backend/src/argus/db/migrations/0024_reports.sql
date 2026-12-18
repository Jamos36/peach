-- Local reports (17B). A report is built from server state of one case (or one run or finding of it) at request
-- time; nothing is stored for a draft. A reviewer's sign-off stores one immutable report version: the full approved
-- report model (argus.reports.model.ReportModel, the same references, counts, claims and analyst text the case
-- already holds; preserved excerpts only as already retained) with its SHA-256 and the SHA-256 of each rendered
-- format. Exports are records of one rendering of a version under a redaction profile with the SHA-256 of the
-- bytes; the bytes are re-rendered on download (after a fresh membership check) and must match the hash.

CREATE TABLE report_versions (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(id),
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('case', 'job', 'finding')),
    job_id TEXT,
    finding_id TEXT,
    version INTEGER NOT NULL,              -- per case and scope, from 1
    model_json TEXT NOT NULL,              -- canonical JSON of the signed model (sorted keys, compact separators)
    model_sha256 TEXT NOT NULL,            -- sha256 of model_json
    content_sha256 TEXT NOT NULL,          -- sha256 of the model content the reviewer previewed (no sign-off block)
    rendered_json TEXT NOT NULL,           -- {"md"|"html"|"csv": sha256} of the unredacted renderings
    signed_by TEXT NOT NULL REFERENCES users(id),
    signed_at TEXT NOT NULL,
    statement TEXT NOT NULL CHECK (length(trim(statement)) > 0),
    expires_at TEXT,
    UNIQUE (case_id, scope_kind, job_id, finding_id, version)
);
CREATE INDEX report_versions_case ON report_versions (case_id, signed_at);

CREATE TRIGGER report_versions_immutable BEFORE UPDATE ON report_versions
BEGIN
    SELECT RAISE(ABORT, 'report versions are immutable');
END;

-- Analyst-entered recommendations of a report scope (the draft's only stored input). Copied into a version on
-- sign-off; later edits never change a signed version.
CREATE TABLE report_recommendations (
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    scope_key TEXT NOT NULL,               -- case | job:<id> | finding:<id>
    text TEXT NOT NULL,
    updated_by TEXT NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (case_id, scope_key)
);

ALTER TABLE exports ADD COLUMN report_version_id TEXT REFERENCES report_versions(id) ON DELETE CASCADE;
ALTER TABLE exports ADD COLUMN profile_json TEXT;   -- argus.reports.model.Redaction
ALTER TABLE exports ADD COLUMN sha256 TEXT;         -- of the rendered bytes
