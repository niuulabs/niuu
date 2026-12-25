DROP INDEX IF EXISTS idx_forge_notification_attachments_thumb_pending;
ALTER TABLE forge_notification_attachments
    DROP CONSTRAINT IF EXISTS forge_notification_attachments_thumb_ready_check,
    DROP CONSTRAINT IF EXISTS forge_notification_attachments_thumb_state_check;
-- 000099's reserved columns go back to empty: nothing filled them before this migration.
UPDATE forge_notification_attachments
SET thumb = NULL, thumb_mime = NULL, poster_w = NULL, poster_h = NULL
WHERE thumb IS NOT NULL OR thumb_mime IS NOT NULL OR poster_w IS NOT NULL OR poster_h IS NOT NULL;
ALTER TABLE forge_notification_attachments
    DROP COLUMN IF EXISTS thumb_updated_at,
    DROP COLUMN IF EXISTS thumb_lease_until,
    DROP COLUMN IF EXISTS thumb_attempts,
    DROP COLUMN IF EXISTS thumb_error,
    DROP COLUMN IF EXISTS thumb_sha256,
    DROP COLUMN IF EXISTS thumb_size,
    DROP COLUMN IF EXISTS thumb_state;
