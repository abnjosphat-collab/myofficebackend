-- Leave Plans (Experimental B4): forward planned leave, separate from the Leaves
-- register (which owns requests and approvals). Entries here are plans: source
-- 'plan' (added ahead by a clerk) or 'roster' (imported AL codes). Approved Leaves
-- are unioned in at read time by GET /api/leave-plans/month, never copied.
-- Run once via scripts/apply_migration.py. RLS enabled, service-role access only.

CREATE TABLE IF NOT EXISTS leave_plans (
    id SERIAL PRIMARY KEY,
    employee_id TEXT NOT NULL,
    employee_name TEXT NOT NULL,
    department TEXT,
    date_from DATE NOT NULL,
    date_to DATE NOT NULL,
    leave_type TEXT NOT NULL DEFAULT 'Annual leave',
    relieving_officer TEXT,
    note TEXT,
    source TEXT NOT NULL DEFAULT 'plan',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT leave_plans_dates_sane CHECK (date_to >= date_from)
);

CREATE INDEX IF NOT EXISTS idx_leave_plans_employee ON leave_plans(employee_id, date_from);
CREATE INDEX IF NOT EXISTS idx_leave_plans_range ON leave_plans(date_from, date_to);
CREATE INDEX IF NOT EXISTS idx_leave_plans_department ON leave_plans(department);

ALTER TABLE leave_plans ENABLE ROW LEVEL SECURITY;
