-- Sage references: companion lookup records behind the Requisitions module.
-- A Sage reference is NOT a procurement requisition (no line items, cost or
-- workflow status), so it gets its own table instead of fake requisition rows.
-- Additive only. Run in the Supabase SQL editor when the owner says so; the
-- backend code tolerates the table being absent only by failing honestly.

CREATE TABLE IF NOT EXISTS requisition_sage_references (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requester_employee_db_id bigint NOT NULL,
    requester_employee_id text NOT NULL DEFAULT '',
    requester_name text NOT NULL DEFAULT '',
    requester_section text NOT NULL DEFAULT '',
    items_text text NOT NULL,
    sage_number text NOT NULL,
    signed boolean NOT NULL DEFAULT false,
    created_by text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One Sage number identifies one reference, globally. Normalised so
-- 'sg-001', ' SG-001 ' and 'SG-001' cannot become three records.
CREATE UNIQUE INDEX IF NOT EXISTS uq_sage_references_number
    ON requisition_sage_references ((upper(trim(sage_number))))
    WHERE trim(sage_number) <> '';

CREATE INDEX IF NOT EXISTS idx_sage_references_requester
    ON requisition_sage_references (requester_employee_db_id);

CREATE INDEX IF NOT EXISTS idx_sage_references_created
    ON requisition_sage_references (created_at DESC);

ALTER TABLE requisition_sage_references ENABLE ROW LEVEL SECURITY;
