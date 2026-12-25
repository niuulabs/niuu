-- Rich notifications S11 (LEX-3067): push delivery rules.
--
-- forge_notifications.spoken_at: when a voice client reported it spoke the
-- notification's speak text (PUT /notifications/{id}/spoken). The first report wins;
-- the push gateway sends the APNs alert passive once it is set (no double ding).
ALTER TABLE forge_notifications ADD COLUMN IF NOT EXISTS spoken_at TIMESTAMP WITH TIME ZONE NULL;

-- forge_push_deliveries.level: how a sent alert interrupted (passive, active or
-- time-sensitive). The rate limit counts a passive alert as a fraction, and the
-- per-stream cap counts only the sounding ones. NULL on rows sent before this
-- migration (their detail ends in "(passive)" when they were passive).
ALTER TABLE forge_push_deliveries ADD COLUMN IF NOT EXISTS level VARCHAR(16) NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'forge_push_deliveries_level_check'
    ) THEN
        ALTER TABLE forge_push_deliveries
            ADD CONSTRAINT forge_push_deliveries_level_check
            CHECK (level IS NULL OR level IN ('passive', 'active', 'time-sensitive'));
    END IF;
END $$;
