-- Long base64 runs (screenshots, image reads) inside session_event_log payloads are
-- stored once per session here and replaced in the row by "niuu-blob:v1:<sha256>".
-- blob_refs lists the hashes a row replaced; readers restore exactly those, so the
-- payload every reader sees is unchanged. Like session_event_log, no FK to sessions:
-- the history outlives the session.
CREATE TABLE IF NOT EXISTS session_event_blobs (
    session_id  UUID NOT NULL,
    sha256      CHAR(64) NOT NULL,
    encoding    VARCHAR(16) NOT NULL CHECK (encoding IN ('base64', 'ascii')),
    data        BYTEA NOT NULL,
    created_at  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    PRIMARY KEY (session_id, sha256)
);

-- PNG/JPEG bytes are already compressed: store them out of line without pglz.
ALTER TABLE session_event_blobs ALTER COLUMN data SET STORAGE EXTERNAL;

ALTER TABLE session_event_log ADD COLUMN IF NOT EXISTS blob_refs TEXT[];
