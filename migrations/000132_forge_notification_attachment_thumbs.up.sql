-- Attachment thumbnails (LEX-3062, rich notifications S6; design §4).
-- Forge renders a thumbnail (poster) for image, PDF, HTML and Markdown attachments in
-- the background after the notification is recorded, and stores it as BYTEA in the
-- `thumb` column 000099 reserved, with `thumb_mime`, `poster_w` and `poster_h`. Kept
-- for as long as the attachment row (forever, D2).
--
-- thumb_state: 'pending' (to render), 'ready' (stored, served at …/thumb), 'failed'
-- (refused, crashed or timed out; thumb_error says why) or 'none' (no thumbnail for
-- this kind, or it could not fit the size bound). Rows recorded before this
-- migration have no thumbnail: 'none'. thumb_attempts and thumb_lease_until fence
-- the background worker's claims, like forge_notification_images.
ALTER TABLE forge_notification_attachments
    ADD COLUMN IF NOT EXISTS thumb_state VARCHAR(16) NOT NULL DEFAULT 'none',
    ADD COLUMN IF NOT EXISTS thumb_size INTEGER NULL,
    ADD COLUMN IF NOT EXISTS thumb_sha256 VARCHAR(64) NULL,
    ADD COLUMN IF NOT EXISTS thumb_error TEXT NULL,
    ADD COLUMN IF NOT EXISTS thumb_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS thumb_lease_until TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS thumb_updated_at TIMESTAMPTZ NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'forge_notification_attachments_thumb_state_check'
    ) THEN
        ALTER TABLE forge_notification_attachments
            ADD CONSTRAINT forge_notification_attachments_thumb_state_check
            CHECK (thumb_state IN ('pending', 'ready', 'failed', 'none'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'forge_notification_attachments_thumb_ready_check'
    ) THEN
        -- A ready thumbnail has its bytes, type, digest and pixel size.
        ALTER TABLE forge_notification_attachments
            ADD CONSTRAINT forge_notification_attachments_thumb_ready_check
            CHECK (
                thumb_state <> 'ready'
                OR (
                    thumb IS NOT NULL AND thumb_mime IS NOT NULL AND thumb_size IS NOT NULL
                    AND thumb_sha256 ~ '^[0-9a-f]{64}$'
                    AND poster_w IS NOT NULL AND poster_h IS NOT NULL
                )
            );
    END IF;
END $$;

-- The worker's queue: the renders still to make, oldest first.
CREATE INDEX IF NOT EXISTS idx_forge_notification_attachments_thumb_pending
    ON forge_notification_attachments (created_at)
    WHERE thumb_state = 'pending';
