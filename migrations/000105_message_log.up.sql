-- What Forge was asked to send to sessions, and what became of it. New tables only: nothing
-- that exists is read, changed or locked, and an older release ignores them.
SET LOCAL lock_timeout = '5s';

-- No foreign key to sessions: an entry outlives its session. No index on names or on words:
-- they can be longer than an index row, and then the whole entry would be refused.
CREATE TABLE IF NOT EXISTS message_log (
    id TEXT PRIMARY KEY,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    request_id TEXT,
    session_id UUID NOT NULL,
    session_name TEXT,
    session_owner TEXT,
    -- The other machine a message left for; NULL for a session of this Forge.
    session_host TEXT,
    sender JSONB NOT NULL,
    sender_session_id UUID,
    -- How Forge knows the sender: credential, relay, named, inferred or answer.
    sender_proof TEXT NOT NULL,
    outcome TEXT NOT NULL,
    outcome_at TIMESTAMPTZ,
    answer_status INTEGER,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_message_log_sent ON message_log (sent_at, id);
CREATE INDEX IF NOT EXISTS idx_message_log_recipient ON message_log (session_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_message_log_sender ON message_log (sender_session_id, sent_at);

-- PostgreSQL prints a row that breaks a rule into its own log. So a text has no rule but the
-- reference, whose error names the key only.
CREATE TABLE IF NOT EXISTS message_log_texts (
    entry_id TEXT UNIQUE REFERENCES message_log (id) ON DELETE CASCADE,
    body TEXT
);
