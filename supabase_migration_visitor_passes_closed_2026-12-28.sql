-- Visitor gate passes: complete the lifecycle with the 'closed' status
-- (draft -> issued -> signed copy filed -> closed) that the design calls for.
-- Additive constraint change only. Run in the Supabase SQL editor.

DO $$
BEGIN
    ALTER TABLE visitor_passes DROP CONSTRAINT IF EXISTS visitor_passes_status_check;
EXCEPTION WHEN undefined_table THEN
    RAISE NOTICE 'visitor_passes does not exist yet; the base migration creates it with all four statuses.';
END $$;

ALTER TABLE visitor_passes
    ADD CONSTRAINT visitor_passes_status_check
    CHECK (status IN ('draft', 'issued', 'signed_filed', 'closed'));
