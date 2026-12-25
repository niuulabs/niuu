-- Rows written since the up migration hold blob tokens instead of their images;
-- dropping the blobs makes those images unrecoverable.
ALTER TABLE session_event_log DROP COLUMN IF EXISTS blob_refs;
DROP TABLE IF EXISTS session_event_blobs;
