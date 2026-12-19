-- Sentinel L7: deeper-context requests per finding are counted by a reservation taken atomically (conditional
-- increment) before the model call, so concurrent requests cannot both pass the limit. Seeded from the deepen
-- records already logged; removed with the finding like its challenge log.
CREATE TABLE finding_deepen_slots (
    finding_id TEXT PRIMARY KEY,
    used INTEGER NOT NULL CHECK (used >= 0)
);
INSERT INTO finding_deepen_slots (finding_id, used)
    SELECT finding_id, count(*) FROM finding_challenges WHERE kind = 'deepen' GROUP BY finding_id;

CREATE TRIGGER finding_deepen_slots_expire_with_finding AFTER DELETE ON findings
WHEN NOT EXISTS (SELECT 1 FROM findings WHERE id = OLD.id)
BEGIN
    DELETE FROM finding_deepen_slots WHERE finding_id = OLD.id;
END;
