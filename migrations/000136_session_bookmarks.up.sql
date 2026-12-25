-- Per-user bookmarks on session messages (LEX-3516). A message is the row the
-- conversation API serves, keyed by its turn id (what the apps hold). ``source_turn_id``
-- is the stored turn the row comes from; ``seq`` is the durable-log seq of that turn's
-- conversation.turn row, when the log has one. The snapshot lets a list render without
-- the transcript. Lists run newest first by (created_at, id).
CREATE TABLE IF NOT EXISTS session_bookmarks (
    id BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    session_id UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    turn_id TEXT NOT NULL CHECK (turn_id <> ''),
    source_turn_id TEXT NOT NULL CHECK (source_turn_id <> ''),
    seq BIGINT CHECK (seq IS NULL OR seq > 0),
    -- The highest log seq already searched for this message's row while seq is null.
    seq_checked_through BIGINT NOT NULL DEFAULT 0 CHECK (seq_checked_through >= 0),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    sender JSONB,
    excerpt TEXT NOT NULL,
    excerpt_truncated BOOLEAN NOT NULL,
    message_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (session_id, user_id, turn_id)
);
CREATE INDEX IF NOT EXISTS idx_session_bookmarks_user_created
    ON session_bookmarks (user_id, created_at DESC, id DESC);
