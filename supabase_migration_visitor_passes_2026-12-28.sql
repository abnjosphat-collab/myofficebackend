-- Visitor gate passes (Annoyances). Paper gate passes become a register:
-- draft -> issued for signatures -> signed copy filed in Documents.
-- An issued pass is preserved; a revision is a new linked pass. Additive only.
-- Run in the Supabase SQL editor when the owner says so.

CREATE TABLE IF NOT EXISTS visitor_passes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pass_ref text NOT NULL UNIQUE,
    visitor_name text NOT NULL,
    visitor_company text NOT NULL DEFAULT '',
    host_employee_db_id bigint NOT NULL,
    host_employee_id text NOT NULL DEFAULT '',
    host_name text NOT NULL DEFAULT '',
    host_section text NOT NULL DEFAULT '',
    purpose text NOT NULL DEFAULT '',
    visit_date date NOT NULL,
    time_in text NOT NULL DEFAULT '',
    time_out text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'issued', 'signed_filed')),
    signed_copy_ref text NOT NULL DEFAULT '',
    revision_of bigint REFERENCES visitor_passes(id),
    created_by text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_visitor_passes_host
    ON visitor_passes (host_employee_db_id);
CREATE INDEX IF NOT EXISTS idx_visitor_passes_status
    ON visitor_passes (status, created_at DESC);

ALTER TABLE visitor_passes ENABLE ROW LEVEL SECURITY;
