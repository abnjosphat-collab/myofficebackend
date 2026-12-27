-- Leaves gain the stable register link (employee_db_id), stamped beside the mine
-- number so the NEC timesheet join survives mine-number renames (F-6 follow-up,
-- owner-approved 2026-12-13). Overtime already carries employee_db_id the same way.
-- Run with scripts/apply_migration.py. Idempotent: re-running skips filled rows.
--
-- Preview run before applying (2026-12-13): 367 leaves total, 367 matchable to
-- exactly one register row by normalized mine number, 0 ambiguous, 0 unmatched.
-- Ambiguous numbers (two register rows sharing one normalized number) are never
-- backfilled — they stay NULL and the frontend detector reports them by count.
--
-- PREVIEW (read-only — expect matchable=367, ambiguous=0, unmatched=0):
--   (the CTE count query used for the preview above; see git history of this file)

BEGIN;

-- Guardrail: both tables must exist (never run blind).
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.tables
                 WHERE table_schema = 'public' AND table_name = 'leaves') THEN
    RAISE EXCEPTION 'public.leaves is missing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'public' AND table_name = 'employees'
                   AND column_name = 'employee_id') THEN
    RAISE EXCEPTION 'public.employees.employee_id is missing';
  END IF;
END
$$;

-- Add the column with the same type as employees.id (integer on this project;
-- resolved dynamically so the file stays correct if ids ever change type).
DO $$
DECLARE
  id_type text;
BEGIN
  SELECT data_type INTO id_type
  FROM information_schema.columns
  WHERE table_schema = 'public' AND table_name = 'employees' AND column_name = 'id';
  IF id_type IS NULL THEN
    RAISE EXCEPTION 'public.employees.id is missing';
  END IF;
  EXECUTE format('ALTER TABLE public.leaves ADD COLUMN IF NOT EXISTS employee_db_id %s', id_type);
END
$$;

-- Backfill only NULL links, only where the normalized mine number matches
-- exactly one register row. Normalization mirrors the app (trim/upper, spaces
-- removed, C-numbers zero-padded to 4 digits, PP-numbers to 3).
WITH reg_clean AS (
  SELECT id, upper(regexp_replace(trim(coalesce(employee_id, '')), '\s+', '', 'g')) AS c
  FROM public.employees
),
reg AS (
  SELECT id,
    CASE
      WHEN c ~ '^PP[0-9]+$' THEN 'PP' || repeat('0', GREATEST(0, 3 - (length(c) - 2))) || substring(c FROM 3)
      WHEN c ~ '^C[0-9]+$' THEN 'C' || repeat('0', GREATEST(0, 4 - (length(c) - 1))) || substring(c FROM 2)
      ELSE c
    END AS norm
  FROM reg_clean
),
lv_clean AS (
  SELECT id, upper(regexp_replace(trim(coalesce(employee_id, '')), '\s+', '', 'g')) AS c
  FROM public.leaves
  WHERE employee_db_id IS NULL
),
lv AS (
  SELECT id,
    CASE
      WHEN c ~ '^PP[0-9]+$' THEN 'PP' || repeat('0', GREATEST(0, 3 - (length(c) - 2))) || substring(c FROM 3)
      WHEN c ~ '^C[0-9]+$' THEN 'C' || repeat('0', GREATEST(0, 4 - (length(c) - 1))) || substring(c FROM 2)
      ELSE c
    END AS norm
  FROM lv_clean
),
m AS (
  SELECT l.id AS leave_id, min(r.id) AS emp_id, count(r.id) AS n
  FROM lv l LEFT JOIN reg r ON r.norm = l.norm AND l.norm <> ''
  GROUP BY l.id
)
UPDATE public.leaves l
SET employee_db_id = m.emp_id
FROM m
WHERE l.id = m.leave_id AND m.n = 1;

-- Verify: no NULL links remain among unambiguously matchable rows (expect 0 0).
SELECT
  count(*) FILTER (WHERE employee_db_id IS NULL) AS still_null,
  count(*) AS total_leaves
FROM public.leaves;

COMMIT;
