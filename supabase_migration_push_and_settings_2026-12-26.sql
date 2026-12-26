-- Push alerts + shared app settings (26 Dec 2026).
-- Service-role only: RLS enabled with no policies, so anon/authenticated
-- keys get nothing; the backend (service key) is the only reader/writer.
-- The VAPID private key lives ONLY in push_config on the server.

create table if not exists public.push_subscriptions (
    id         uuid primary key default gen_random_uuid(),
    user_id    uuid not null,
    endpoint   text not null unique,
    p256dh     text not null,
    auth       text not null,
    created_at timestamptz not null default now()
);
alter table public.push_subscriptions enable row level security;

create table if not exists public.push_config (
    id             int primary key check (id = 1),
    vapid_public   text,
    vapid_private  text,
    subject        text not null default 'mailto:admin@myoffice.local',
    updated_at     timestamptz not null default now()
);
alter table public.push_config enable row level security;
insert into public.push_config (id) values (1) on conflict (id) do nothing;

create table if not exists public.app_settings (
    key        text primary key,
    value      jsonb not null,
    updated_at timestamptz not null default now()
);
alter table public.app_settings enable row level security;

-- One push per reminder, ever (the scheduler's guard).
alter table public.tasks_events
    add column if not exists reminder_pushed_at timestamptz;
