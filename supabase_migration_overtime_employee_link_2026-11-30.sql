-- Run on the MyOffice database before releasing numberless overtime.
-- Existing overtime and employee rows are not rewritten.
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.overtime'::regclass
          AND confrelid = 'public.employees'::regclass
          AND conname = 'fk_overtime_employee' AND contype = 'f'
    ) THEN
        RAISE EXCEPTION 'Expected the MyOffice overtime mine-number foreign key. Check the project and schema.';
    END IF;
END $$;

ALTER TABLE public.overtime
    ADD COLUMN IF NOT EXISTS employee_db_id bigint,
    ALTER COLUMN employee_id DROP NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.overtime'::regclass AND conname = 'fk_overtime_employee_db'
    ) THEN
        ALTER TABLE public.overtime ADD CONSTRAINT fk_overtime_employee_db
            FOREIGN KEY (employee_db_id) REFERENCES public.employees (id) ON DELETE RESTRICT;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.overtime'::regclass AND conname = 'overtime_has_employee_link'
    ) THEN
        ALTER TABLE public.overtime ADD CONSTRAINT overtime_has_employee_link
            CHECK (employee_id IS NOT NULL OR employee_db_id IS NOT NULL) NOT VALID;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS overtime_employee_db_id_idx ON public.overtime (employee_db_id)
    WHERE employee_db_id IS NOT NULL;

-- Match the existing exact-duplicate rule for requests with clock times.
CREATE UNIQUE INDEX IF NOT EXISTS overtime_one_live_request_per_linked_slot
    ON public.overtime (employee_db_id, date, start_time, end_time)
    WHERE employee_db_id IS NOT NULL AND start_time IS NOT NULL AND end_time IS NOT NULL
      AND coalesce(status, '') NOT IN ('rejected', 'cancelled');

NOTIFY pgrst, 'reload schema';
COMMIT;
