-- CMMS category (25 Dec 2026): the four eMaint files as first-class registers.
-- Additive only: five new tables, no changes to any live table. Links to the
-- live registers are plain text keys matched at import (equipment.equipment_id,
-- spares.stock_code, employees.id) because the eMaint export predates them;
-- cmms_contacts.employee_db_id is the one hard link (personnel only, by design).
-- Idempotent: safe to re-run.

create table if not exists public.cmms_assets (
    id bigserial primary key,
    emaint_number integer,
    asset_code text not null unique,
    description text not null,
    asset_type text,
    model_number text,
    manufacturer text,
    criticality text,
    department text,
    parent_asset_text text,
    parent_asset_id bigint references public.cmms_assets(id) on delete set null,
    process_area text,
    available_status text,
    available_for_service boolean,
    planned_production_time text,
    drive_size text,
    equipment_id text,
    section text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cmms_parts (
    id bigserial primary key,
    emaint_number integer,
    part_number text not null unique,
    description text not null,
    unit_of_measure text,
    stock_item boolean,
    critical boolean not null default false,
    include_in_reorder boolean not null default false,
    disable_part_adjustments boolean not null default false,
    stocksite text,
    stock_code text,
    section text not null default '',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cmms_asset_parts (
    id bigserial primary key,
    asset_id bigint not null references public.cmms_assets(id) on delete cascade,
    part_id bigint not null references public.cmms_parts(id) on delete cascade,
    quantity numeric not null default 1,
    note text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (asset_id, part_id)
);

create table if not exists public.cmms_contacts (
    id bigserial primary key,
    employee_db_id integer not null unique,
    employee_id text not null,
    contact_code text,
    emaint_number integer,
    calendar text,
    category text,
    company text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cmms_assignments (
    id bigserial primary key,
    assignment_number integer not null unique,
    contact_id bigint references public.cmms_contacts(id) on delete set null,
    employee_db_id integer,
    employee_id text,
    asset_id bigint references public.cmms_assets(id) on delete set null,
    asset_text text,
    work_order_text text,
    starts_at timestamptz,
    ends_at timestamptz,
    assignment_status text,
    status_code text,
    created_by_text text,
    updated_by_text text,
    source_created_at timestamptz,
    source_updated_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists cmms_assets_type_idx on public.cmms_assets (asset_type);
create index if not exists cmms_assets_status_idx on public.cmms_assets (available_status);
create index if not exists cmms_assets_parent_idx on public.cmms_assets (parent_asset_id);
create index if not exists cmms_assets_equipment_idx on public.cmms_assets (equipment_id);
create index if not exists cmms_parts_stock_code_idx on public.cmms_parts (stock_code);
create index if not exists cmms_asset_parts_asset_idx on public.cmms_asset_parts (asset_id);
create index if not exists cmms_asset_parts_part_idx on public.cmms_asset_parts (part_id);
create index if not exists cmms_assignments_contact_idx on public.cmms_assignments (contact_id);
create index if not exists cmms_assignments_asset_idx on public.cmms_assignments (asset_id);
create index if not exists cmms_assignments_employee_idx on public.cmms_assignments (employee_db_id);
create index if not exists cmms_assignments_window_idx on public.cmms_assignments (starts_at desc);

alter table public.cmms_assets enable row level security;
alter table public.cmms_parts enable row level security;
alter table public.cmms_asset_parts enable row level security;
alter table public.cmms_contacts enable row level security;
alter table public.cmms_assignments enable row level security;
