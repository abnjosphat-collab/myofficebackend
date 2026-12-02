-- Documents: rendition records (DRAFT — NOT APPLIED — DO NOT RUN YET).
--
-- 1. One new table, `document_renditions`: a print-ready PDF rendered from a
--    stored office file, pinned to the source version it was rendered from
--    (document id + source checksum) and to the renderer/config fingerprint,
--    with honest states (queued → processing → ready | unsupported |
--    password_required | failed | stale). The PDF bytes live in storage at
--    print-copies/renditions/{document_id}/{source_checksum}.pdf; this table
--    holds only the pointer and the metadata, never the bytes.
-- 2. Additive only: no existing table is altered and nothing is backfilled.
--    Until this lands, POST /api/documents/{id}/rendition returns the record
--    in the response (and stamps the additive rendition_* columns only when a
--    follow-up adds them to documents — the endpoint probes, never assumes).
-- 3. Rerunnable: IF NOT EXISTS throughout, one row per (document, checksum).
--
-- Deliberately NOT a versions table: version pinning stays omit-or-doc-id,
-- exactly like GET /api/documents/{id}/content. A versions table, if one is
-- ever wanted, is a separate decision with its own migration.
--
-- Rollback: drop table public.document_renditions; (then remove the stored
--           print-copies/renditions/ objects whose rows pointed at them).
begin;

do $$
begin
  if to_regclass('public.documents') is null then
    raise exception 'documents is missing. Run supabase_migration_documents_v2.sql first. Nothing was changed.';
  end if;
end $$;

create table if not exists public.document_renditions (
  id uuid primary key default gen_random_uuid(),
  document_id uuid not null references public.documents (id) on delete cascade,
  version uuid not null,
  source_checksum text not null,
  renderer text not null,
  state text not null
    check (state in ('queued', 'processing', 'ready', 'unsupported', 'password_required', 'failed', 'stale')),
  storage_path text,
  page_count integer check (page_count is null or page_count > 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (document_id, source_checksum)
);

create index if not exists document_renditions_document_idx
  on public.document_renditions (document_id, updated_at desc);

-- Only the backend (service role) reads or writes this table.
alter table public.document_renditions enable row level security;

do $$
declare
  cols int;
begin
  select count(*) into cols from information_schema.columns
  where table_schema = 'public' and table_name = 'document_renditions'
    and column_name in ('document_id', 'version', 'source_checksum', 'renderer',
                        'state', 'storage_path', 'page_count');
  if cols <> 7 then
    raise exception 'Expected the seven rendition columns, found %. Rolled back.', cols;
  end if;
  raise notice 'document_renditions ready (draft). No existing table was changed.';
end $$;

commit;
