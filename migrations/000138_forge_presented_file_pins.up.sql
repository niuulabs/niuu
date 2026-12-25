-- Notification attachments (LEX-3057) on PostgresPresentedFileStore: who made each copy,
-- when it was last used, and the pins that keep a file's bytes past its session.
ALTER TABLE forge_presented_files ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT '';
ALTER TABLE forge_presented_files ADD COLUMN IF NOT EXISTS used_at TIMESTAMPTZ;
UPDATE forge_presented_files SET used_at = stored_at WHERE used_at IS NULL;
ALTER TABLE forge_presented_files ALTER COLUMN used_at SET NOT NULL;

-- One row per {root}/_pinned/{sha256}. session_id and file_id name the copy it was made
-- from (no foreign key: the pin outlives it); copied is true when the volume has no hard
-- links, so the pin takes room of its own.
CREATE TABLE IF NOT EXISTS forge_presented_pins (
    sha256 TEXT PRIMARY KEY,
    size BIGINT NOT NULL CHECK (size >= 0),
    session_id UUID NOT NULL,
    file_id TEXT NOT NULL,
    copied BOOLEAN NOT NULL,
    pinned_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forge_presented_pins_pinned_at ON forge_presented_pins (pinned_at);
