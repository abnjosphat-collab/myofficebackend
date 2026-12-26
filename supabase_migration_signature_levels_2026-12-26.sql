-- ============================================================
-- Three signature levels for leaves and overtime
-- Date: 2026-12-26. Additive only; run via scripts/apply_migration.py.
--
-- Level 1 (Foreman): winder technicians, foremen, supervisors.
-- Level 2 (Section Head): management + graduate trainees (never the
--   Engineering Manager); a foreman may stand in for this level.
-- Level 3 (HOD): the Engineering Manager or anyone in management.
-- Levels sign in strict order; status becomes 'approved' only when
-- level 3 signs (interim signings keep status 'pending'). Eligibility
-- is enforced server-side from the signer's personnel designation
-- (app/signature_levels.py). Each level stamps who signed, when, and
-- the drawn signature, so the full chain stays on the record.
--
-- Rollback: drop the nine columns from each table.
-- ============================================================

ALTER TABLE public.leaves
  ADD COLUMN IF NOT EXISTS sig_level_1_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_1_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_1_signature TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_2_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_2_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_2_signature TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_3_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_3_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_3_signature TEXT;

ALTER TABLE public.overtime
  ADD COLUMN IF NOT EXISTS sig_level_1_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_1_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_1_signature TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_2_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_2_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_2_signature TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_3_by TEXT,
  ADD COLUMN IF NOT EXISTS sig_level_3_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS sig_level_3_signature TEXT;

SELECT 'signature level columns added to leaves and overtime.' AS result;
