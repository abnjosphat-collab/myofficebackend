-- Owner-requested data fix (19 Dec 2026):
--   * Tafadzwa Matangira (employees.id 38839) carries dummy values TBA34 / 99999999999999 and
--     Elias Mwazha (id 38821) carries C110000 / 22 2222 22222, entered when a mine number and a
--     national ID were still required. The owner holds neither real value; both fields are
--     optional now, so the dummy values are removed (mine number -> NULL, national ID -> '').
--   * Edson Mavhondo (id 38819) has transferred out ("no longer with us"): archive his record.
--   * History rows carrying the two dummy mine numbers are re-pointed the same way the API
--     carries an id change (leaves.employee_id is NOT NULL, so it becomes ''; overtime and
--     ppe_records become NULL). Mavhondo's history is untouched: archiving keeps it linked.
-- Protocol (backend AGENTS.md): read-only dry run done 19 Dec 2026 (rows + counts confirmed),
-- backups of every touched row taken inside this file, one transaction, guard aborts if the
-- live data differs from what was checked, verify afterwards with read-only queries.
-- Backup tables created: backup_employees_dummy_cleanup_20261219,
-- backup_ppe_dummy_cleanup_20261219, backup_overtime_dummy_cleanup_20261219,
-- backup_leaves_dummy_cleanup_20261219. Drop them once the fix is accepted.

begin;

create table if not exists backup_employees_dummy_cleanup_20261219 as
  select * from employees where id in (38819, 38821, 38839);
create table if not exists backup_overtime_dummy_cleanup_20261219 as
  select * from overtime where employee_id in ('TBA34', 'C110000');
create table if not exists backup_leaves_dummy_cleanup_20261219 as
  select * from leaves where employee_id in ('TBA34', 'C110000');
create table if not exists backup_ppe_dummy_cleanup_20261219 as
  select * from ppe_records where employee_id in ('TBA34', 'C110000');

do $$
begin
  if (select count(*) from employees where id in (38819, 38821, 38839)) <> 3 then
    raise exception 'guard: expected exactly 3 employee rows (38819, 38821, 38839)';
  end if;
  if (select employee_id from employees where id = 38839) is distinct from 'TBA34'
     or (select id_number from employees where id = 38839) is distinct from '99999999999999' then
    raise exception 'guard: employee 38839 no longer holds TBA34 / 99999999999999; aborting';
  end if;
  if (select employee_id from employees where id = 38821) is distinct from 'C110000'
     or (select id_number from employees where id = 38821) is distinct from '22 2222 22222' then
    raise exception 'guard: employee 38821 no longer holds C110000 / 22 2222 22222; aborting';
  end if;
  if (select archived from employees where id = 38819) is distinct from false then
    raise exception 'guard: employee 38819 is no longer active; aborting';
  end if;
end $$;

update employees
   set employee_id = null, id_number = '', updated_at = now()
 where id = 38839 and employee_id = 'TBA34' and id_number = '99999999999999';

update employees
   set employee_id = null, id_number = '', updated_at = now()
 where id = 38821 and employee_id = 'C110000' and id_number = '22 2222 22222';

update employees
   set archived = true, updated_at = now()
 where id = 38819 and archived = false;

update overtime    set employee_id = null where employee_id in ('TBA34', 'C110000');
update leaves      set employee_id = ''   where employee_id in ('TBA34', 'C110000');
update ppe_records set employee_id = null where employee_id in ('TBA34', 'C110000');

commit;
