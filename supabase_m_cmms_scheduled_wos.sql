-- CMMS Scheduled Work Orders (25 Dec 2026): the eMaint scheduled-WO templates
-- (Scheduled-WOs.csv, 373 rows) as a fifth CMMS register. Additive only.
-- asset_id is matched at import by the asset/parent named in the description
-- (the export carries no asset column); assignments link to these rows by
-- work order text at read time, so no fragile FK is stored for that link.
-- Idempotent: safe to re-run.

create table if not exists public.cmms_scheduled_work_orders (
    id bigserial primary key,
    emaint_number integer not null unique,
    description text not null,
    task_text text,
    type_code text,
    enabled boolean not null default true,
    has_projections boolean,
    projection_length text,
    projection_interval text,
    suppression_days text,
    populate_children_assets boolean,
    copy_custom_fields boolean,
    schedule_interval text,
    schedule_interval_amount text,
    is_shadow boolean,
    lead_time text,
    align_based_on text,
    start_time text,
    asset_id bigint references public.cmms_assets(id) on delete set null,
    asset_text text,
    created_by_text text,
    updated_by_text text,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists cmms_swo_asset_idx on public.cmms_scheduled_work_orders (asset_id);
create index if not exists cmms_swo_enabled_idx on public.cmms_scheduled_work_orders (enabled);
create index if not exists cmms_swo_interval_idx on public.cmms_scheduled_work_orders (schedule_interval);

alter table public.cmms_scheduled_work_orders enable row level security;
