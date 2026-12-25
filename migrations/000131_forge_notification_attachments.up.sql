-- Documents attached to Forge notifications (LEX-3057, rich notifications S1).
-- One row per attachment, recorded in the notification's own transaction. The bytes
-- stay in Forge's durable presented-file store, pinned by sha256 so deleting the
-- session that presented them never deletes them (documents are kept forever).
-- pinned_until NULL means forever; it is reserved for a future retention policy.
-- state is 'ready' (bytes kept) or 'missing' (the producer named a file Forge did not
-- hold when it recorded the notification; error says why). thumb/poster columns are
-- filled by the thumbnail slice (S6) and stay NULL until then.
CREATE TABLE IF NOT EXISTS forge_notification_attachments (
    notification_id UUID NOT NULL REFERENCES forge_notifications(id) ON DELETE CASCADE,
    idx SMALLINT NOT NULL CHECK (idx >= 0),
    file_id TEXT NOT NULL,
    source_session_id UUID NULL,
    role VARCHAR(16) NOT NULL CHECK (role IN ('primary', 'supporting')),
    kind VARCHAR(16) NOT NULL,
    name TEXT NOT NULL,
    mime VARCHAR(255) NOT NULL,
    size BIGINT NOT NULL CHECK (size >= 0),
    sha256 VARCHAR(64) NOT NULL,
    label TEXT NULL,
    alt TEXT NULL,
    thumb BYTEA NULL,
    thumb_mime VARCHAR(64) NULL,
    poster_w INTEGER NULL CHECK (poster_w > 0),
    poster_h INTEGER NULL CHECK (poster_h > 0),
    state VARCHAR(16) NOT NULL DEFAULT 'ready' CHECK (state IN ('ready', 'missing')),
    error TEXT NULL,
    pinned_until TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (notification_id, idx),
    CHECK (state <> 'missing' OR error IS NOT NULL),
    CHECK (state <> 'ready' OR sha256 ~ '^[0-9a-f]{64}$')
);

-- Which notifications hold a given file (storage accounting and backfill, S9).
CREATE INDEX IF NOT EXISTS idx_forge_notification_attachments_sha256
    ON forge_notification_attachments (sha256) WHERE state = 'ready';

-- A later notification replaces this one (its `supersedes` named our correlation id).
-- No default, so adding the column rewrites nothing.
ALTER TABLE forge_notifications
    ADD COLUMN IF NOT EXISTS superseded_by_notification_id UUID NULL;

-- `supersedes` looks up an owner's not-yet-superseded notifications by correlation id.
CREATE INDEX IF NOT EXISTS idx_forge_notifications_unsuperseded_correlation
    ON forge_notifications (owner_id, correlation_id)
    WHERE superseded_by_notification_id IS NULL AND correlation_id IS NOT NULL;

-- The rows one notification superseded, read back to announce them.
CREATE INDEX IF NOT EXISTS idx_forge_notifications_superseded_by
    ON forge_notifications (superseded_by_notification_id)
    WHERE superseded_by_notification_id IS NOT NULL;
