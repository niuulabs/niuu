ALTER TABLE forge_push_deliveries DROP CONSTRAINT IF EXISTS forge_push_deliveries_level_check;
ALTER TABLE forge_push_deliveries DROP COLUMN IF EXISTS level;
ALTER TABLE forge_notifications DROP COLUMN IF EXISTS spoken_at;
