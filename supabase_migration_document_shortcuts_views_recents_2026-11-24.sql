-- ============================================================
-- Document library, personal layer: per-user shortcuts, saved views and recent opens
-- File: backend/supabase_migration_document_shortcuts_views_recents_2026-11-24.sql
-- Date: 2026-11-24. DRAFT, NOT APPLIED: review before running in the Supabase SQL Editor.
-- Safe to re-run (idempotent). Creates new tables only; it never modifies an existing table,
-- index, trigger or policy, changes no file in storage and deletes no document.
--
-- What it adds (all per-user, all owned by the person they belong to):
--  1. document_shortcuts: a person's pinned files (quick links to documents they open often).
--  2. document_saved_views: a person's named search setups (the filter choices of GET /search, kept as JSON).
--  3. document_recent_opens: a person's recently opened files, one row per (person, file), refreshed on open.
--
-- Access follows the rest of the document library: only the backend (service role) reads or writes these
-- tables, so no permissive policies are granted here (see supabase_migration_close_permissive_access.sql).
-- ============================================================

-- -- 1. Pinned files ---------------------------------------------------------------
create table if not exists public.document_shortcuts (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null,                          -- Supabase auth user id (app users.user_id / auth.users.id)
  document_id   uuid not null references public.documents(id) on delete cascade,
  label         text not null default '',               -- an optional shorter name the person gives the pin
  sort_order    integer not null default 1000,
  created_at    timestamptz not null default now(),
  constraint document_shortcuts_one_pin_per_file unique (user_id, document_id)
);

create index if not exists document_shortcuts_user_idx on public.document_shortcuts (user_id, sort_order);

-- -- 2. Named search setups ----------------------------------------------------------
create table if not exists public.document_saved_views (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null,
  name          text not null,                          -- shown in the person's own list, e.g. "Pump SOPs"
  params        jsonb not null default '{}'::jsonb,     -- the GET /search query it replays (q, folder_id, types, ...)
  sort          text not null default '',
  dir           text not null default '',
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  constraint document_saved_views_one_name_per_user unique (user_id, name)
);

create index if not exists document_saved_views_user_idx on public.document_saved_views (user_id);

drop trigger if exists document_saved_views_updated_at on public.document_saved_views;
create trigger document_saved_views_updated_at
  before update on public.document_saved_views
  for each row execute function public.set_updated_at();

-- -- 3. Recently opened files ----------------------------------------------------------
create table if not exists public.document_recent_opens (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null,
  document_id   uuid not null references public.documents(id) on delete cascade,
  opened_at     timestamptz not null default now(),      -- refreshed on every open (upsert on the unique pair)
  constraint document_recent_opens_one_row_per_open unique (user_id, document_id)
);

create index if not exists document_recent_opens_user_idx on public.document_recent_opens (user_id, opened_at desc);

-- Only the backend (service role) reads or writes these tables.
alter table public.document_shortcuts   enable row level security;
alter table public.document_saved_views enable row level security;
alter table public.document_recent_opens enable row level security;

-- ============================================================
-- Check afterwards (read-only):
--    select table_name from information_schema.tables
--    where table_schema = 'public'
--      and table_name in ('document_shortcuts', 'document_saved_views', 'document_recent_opens');
-- ============================================================
