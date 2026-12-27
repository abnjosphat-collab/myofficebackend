-- Work order artisan entries (16 Dec 2026): each artisan who works a job records
-- their own entry — name, what they did, optional cause, times, date, signature —
-- instead of overwriting the single artisan report slot on work_orders. Append-only:
-- entries are never edited or deleted by the API. Additive only; idempotent.
-- Apply in the MyOffice project's Supabase SQL Editor (or Management API as usual).

create table if not exists public.work_order_artisan_entries (
    id bigserial primary key,
    work_order_id bigint not null references public.work_orders(id) on delete cascade,
    artisan_name text not null,
    work_done text not null,
    cause_of_failure text,
    time_work_started text,
    time_work_finished text,
    entry_date date,
    artisan_sign text,
    author_user_id text,
    created_at timestamptz not null default now()
);

create index if not exists work_order_artisan_entries_work_order_id_created_at_idx
    on public.work_order_artisan_entries (work_order_id, created_at, id);

comment on table public.work_order_artisan_entries is
    'Per-artisan work entries on a maintenance work order (append-only). The single
     work_done_details/artisan_* columns on work_orders remain the summary report.';
