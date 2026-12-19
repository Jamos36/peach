-- Sentinel L2: report version numbers are unique per case and scope. The table's UNIQUE constraint includes the
-- nullable job_id / finding_id columns, and SQLite treats NULLs as distinct, so case-scope versions were never
-- constrained. Sign-off now numbers versions under the write lock; this index enforces it.
CREATE UNIQUE INDEX report_versions_number ON report_versions
    (case_id, scope_kind, coalesce(job_id, ''), coalesce(finding_id, ''), version);
