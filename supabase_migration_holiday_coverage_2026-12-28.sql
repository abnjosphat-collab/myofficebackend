-- Holiday coverage confirmations: a supervisor confirms the staffing PLAN
-- for a date (who is expected to work on a holiday). A confirmation is a
-- plan fact only — it creates no hours, overtime or attendance.
-- Additive only. Run in the Supabase SQL editor when the owner says so.

CREATE TABLE IF NOT EXISTS holiday_coverage_confirmations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    coverage_date date NOT NULL,
    employee_id text NOT NULL,
    employee_name text NOT NULL DEFAULT '',
    section text NOT NULL DEFAULT '',
    confirmed_by text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One confirmation per person per date.
CREATE UNIQUE INDEX IF NOT EXISTS uq_holiday_coverage_person_date
    ON holiday_coverage_confirmations (coverage_date, employee_id);

CREATE INDEX IF NOT EXISTS idx_holiday_coverage_date
    ON holiday_coverage_confirmations (coverage_date);

ALTER TABLE holiday_coverage_confirmations ENABLE ROW LEVEL SECURITY;
