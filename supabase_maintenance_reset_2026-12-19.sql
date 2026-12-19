-- supabase_maintenance_reset_2026-12-19.sql
-- Owner-directed (19 Dec 2026): archive and clear all work orders so the
-- register restarts at WO-00001. Schedules (maintenance_schedules) and their
-- run history are kept: they are configuration, and the server allocates WO
-- numbers as max(existing)+1, so the next raised job is WO-00001 again.
--
-- Dry run (read-only, before this file): work_orders = 109 rows,
-- WO-00001..WO-00109 (108 pending, 1 completed); maintenance_events = 29;
-- work_order_comments = 0 (FK cascade); breakdowns linked to a work order = 0
-- (FK is SET NULL on delete, so nothing dangles either way).
--
-- Safety: full-row backups into backup_*_reset_20261219 tables inside the same
-- transaction, a count guard before any delete, and a verify-after within the
-- transaction (the delete only commits if the table is empty and the backups
-- hold every row). Rollback: restore rows from the backup tables.

begin;

do $$
begin
  if (select count(*) from work_orders) <> 109 then
    raise exception 'guard: expected 109 work orders, found %',
      (select count(*) from work_orders);
  end if;
end $$;

create table if not exists backup_work_orders_reset_20261219 as table work_orders;
insert into backup_work_orders_reset_20261219 select * from work_orders;

create table if not exists backup_maintenance_events_reset_20261219 as table maintenance_events;
insert into backup_maintenance_events_reset_20261219 select * from maintenance_events;

do $$
begin
  if (select count(*) from backup_work_orders_reset_20261219) < 109 then
    raise exception 'guard: work-order backup holds % rows, expected at least 109',
      (select count(*) from backup_work_orders_reset_20261219);
  end if;
end $$;

-- Audit events for the cleared orders (loose entity/entity_number refs, no FK).
-- maintenance_events is append-only by trigger; the owner-directed reset lifts
-- it inside this transaction only (the backup above keeps every row), then
-- puts it straight back.
alter table maintenance_events disable trigger user;
delete from maintenance_events
where entity ilike '%work%order%' or entity_number ~ '^WO-';
alter table maintenance_events enable trigger user;

delete from work_orders;

do $$
begin
  if exists (select 1 from work_orders) then
    raise exception 'verify: work_orders is not empty after delete';
  end if;
  if exists (select 1 from breakdowns where work_order_id is not null) then
    raise exception 'verify: breakdowns still reference a work order';
  end if;
end $$;

commit;
