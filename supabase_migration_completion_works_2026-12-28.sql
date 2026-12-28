-- Completion of works register (Documents-owned). Signed completion paper
-- circulates and must be findable afterwards. Additive only.
-- Run in the Supabase SQL editor when the owner says so.

CREATE TABLE IF NOT EXISTS completion_works (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reference text NOT NULL UNIQUE,
    title text NOT NULL,
    work_ref text NOT NULL DEFAULT '',
    notes text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'prepared' CHECK (status IN ('prepared', 'with_signatory', 'signed_filed')),
    signatory_name text NOT NULL DEFAULT '',
    signed_copy_ref text NOT NULL DEFAULT '',
    revision_of bigint REFERENCES completion_works(id),
    created_by text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_completion_works_status
    ON completion_works (status, created_at DESC);

ALTER TABLE completion_works ENABLE ROW LEVEL SECURITY;
