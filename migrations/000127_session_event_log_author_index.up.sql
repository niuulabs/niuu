-- The human messages that name their author, for the read a restarting broker makes.
-- A long session holds hundreds of megabytes of `user` payloads (tool output) and a
-- handful of authors; without this index the read unpacks every one of those payloads.
-- `kind` comes first so building the index, and each insert, looks inside a payload only
-- for these two kinds. The predicate must stay the one the query names
-- (_AUTHORED_ROWS_SQL in pg_session_event_log.py), or Postgres cannot use the index.
CREATE INDEX IF NOT EXISTS idx_session_event_log_author
    ON session_event_log (session_id, seq)
    WHERE kind IN ('user', 'user_confirmed') AND payload ? 'author';
