-- The launch marker of 000135, per session: a machine serves several sessions through its
-- slots (000107), and each slot's runtime is started for its own launch. The markers
-- already recorded on compute_leases move to the slot of the session they name.
-- compute_leases.runtime_launch_mark is no longer read or written.
ALTER TABLE compute_slots ADD COLUMN IF NOT EXISTS runtime_launch_mark TEXT;
UPDATE compute_slots s
SET runtime_launch_mark = l.runtime_launch_mark
FROM compute_leases l
WHERE s.allocation_id = l.id
  AND s.runtime_launch_mark IS NULL
  AND split_part(l.runtime_launch_mark, ':', 1) = s.session_id::text;
