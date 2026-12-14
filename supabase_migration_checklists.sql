-- Machine checklists (Experimental B2): templates parsed from the paper workbooks
-- (scripts/parse_checklists.py), filled records, and per-item results.
-- Run once in Supabase (or via scripts/apply_migration.py), then run
-- supabase_seed_checklist_templates.sql. RLS enabled, service-role access only.

CREATE TABLE IF NOT EXISTS checklist_templates (
    id SERIAL PRIMARY KEY,
    machine_type TEXT NOT NULL,
    title TEXT NOT NULL,
    trade TEXT NOT NULL,
    frequency TEXT NOT NULL,
    document_no TEXT DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS checklist_sections (
    id SERIAL PRIMARY KEY,
    template_id BIGINT NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE,
    title TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id SERIAL PRIMARY KEY,
    section_id BIGINT NOT NULL REFERENCES checklist_sections(id) ON DELETE CASCADE,
    component TEXT NOT NULL,
    task TEXT NOT NULL,
    method TEXT DEFAULT '',
    standard TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS checklist_records (
    id SERIAL PRIMARY KEY,
    template_id BIGINT NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE,
    equipment_id BIGINT,
    vehicle_id BIGINT REFERENCES vehicles(id) ON DELETE SET NULL,
    checklist_date DATE NOT NULL,
    performed_by TEXT,
    job_card_ref TEXT,
    time_from TEXT,
    time_to TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS checklist_results (
    id SERIAL PRIMARY KEY,
    record_id BIGINT NOT NULL REFERENCES checklist_records(id) ON DELETE CASCADE,
    item_id BIGINT NOT NULL REFERENCES checklist_items(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_checklist_templates_machine ON checklist_templates(machine_type, trade, frequency);
CREATE INDEX IF NOT EXISTS idx_checklist_sections_template ON checklist_sections(template_id);
CREATE INDEX IF NOT EXISTS idx_checklist_items_section ON checklist_items(section_id);
CREATE INDEX IF NOT EXISTS idx_checklist_records_date ON checklist_records(checklist_date DESC);
CREATE INDEX IF NOT EXISTS idx_checklist_records_template ON checklist_records(template_id, checklist_date DESC);
CREATE INDEX IF NOT EXISTS idx_checklist_records_vehicle ON checklist_records(vehicle_id, checklist_date DESC);
CREATE INDEX IF NOT EXISTS idx_checklist_results_record ON checklist_results(record_id);
CREATE INDEX IF NOT EXISTS idx_checklist_results_item ON checklist_results(item_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_checklist_results_record_item ON checklist_results(record_id, item_id);

ALTER TABLE checklist_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE checklist_sections ENABLE ROW LEVEL SECURITY;
ALTER TABLE checklist_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE checklist_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE checklist_results ENABLE ROW LEVEL SECURITY;
