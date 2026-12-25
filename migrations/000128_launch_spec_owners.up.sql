-- Who saved each user launch spec. Specs saved before this keep '' in both: everyone
-- may read them, and only an administrator may change or delete them.
ALTER TABLE volundr_launch_specs ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT '';
ALTER TABLE volundr_launch_specs ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT '';
