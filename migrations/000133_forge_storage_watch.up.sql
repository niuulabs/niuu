-- The storage watch over the presented-file store (LEX-3065, rich notifications S9;
-- design §4). One row per watched store ('presented_files'). Kept in Postgres so a
-- Forge restart never sends a notice twice:
--   armed          the next crossing of the threshold sends an info notice; cleared
--                  when one is sent, set again once usage drops below the threshold.
--   crossings      info notices sent so far.
--   last_below_at  the last run that found usage below the threshold: it names the
--                  next crossing's dedupe key, so a crossing is never mistaken for an
--                  earlier one (a save that failed after its notice went out).
--   last_full_day  the UTC day of the last "storage is full" error notice: at most
--                  one a day.
-- The last measurement (used/quota bytes, when) is what /health shows. Nothing here
-- ever deletes a file: freeing space is the owner's call.
CREATE TABLE IF NOT EXISTS forge_storage_watch (
    name TEXT PRIMARY KEY,
    armed BOOLEAN NOT NULL DEFAULT TRUE,
    crossings INTEGER NOT NULL DEFAULT 0 CHECK (crossings >= 0),
    info_notices INTEGER NOT NULL DEFAULT 0 CHECK (info_notices >= 0),
    error_notices INTEGER NOT NULL DEFAULT 0 CHECK (error_notices >= 0),
    last_full_day DATE NULL,
    last_run_at TIMESTAMPTZ NULL,
    last_used_bytes BIGINT NULL CHECK (last_used_bytes >= 0),
    last_quota_bytes BIGINT NULL CHECK (last_quota_bytes > 0),
    last_info_at TIMESTAMPTZ NULL,
    last_below_at TIMESTAMPTZ NULL,
    last_error_at TIMESTAMPTZ NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
