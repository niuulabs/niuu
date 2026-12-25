DROP TABLE IF EXISTS forge_presented_pins;
ALTER TABLE forge_presented_files DROP COLUMN IF EXISTS used_at;
ALTER TABLE forge_presented_files DROP COLUMN IF EXISTS origin;
