-- The marker of the launch a VM runtime was started for (LEX-3383): a session id and
-- a SHA-256 of the launch id, never the id itself. A column of its own, not the lease
-- payload, so older controllers (ComputeLease forbids extra fields) still read every lease.
ALTER TABLE compute_leases ADD COLUMN IF NOT EXISTS runtime_launch_mark TEXT;
