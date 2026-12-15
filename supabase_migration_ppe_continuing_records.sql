-- One continuing record per item per person. Past issues live in issue_history (a jsonb
-- array of snapshots: dates, item, size, issued by, condition, notes, status) instead of
-- separate lookalike rows. Any duplicate live records fold into the newest one; the
-- superseded issues move into its history with their details intact, then are deleted.
alter table ppe_records
  add column if not exists issue_history jsonb not null default '[]'::jsonb;

with base as (
  select *,
         coalesce(employee_db_id::text, upper(employee_id)) as person_key
  from ppe_records
  where status <> 'archived'
    and coalesce(employee_db_id::text, upper(employee_id)) is not null
),
dup_groups as (
  select person_key, department, ppe_type
  from base
  group by person_key, department, ppe_type
  having count(*) > 1
),
ranked as (
  select b.id,
         b.person_key,
         b.department,
         b.ppe_type,
         row_number() over (
           partition by b.person_key, b.department, b.ppe_type
           order by coalesce(b.issue_date::text, ''), b.id
         ) as rn,
         count(*) over (partition by b.person_key, b.department, b.ppe_type) as grp_n
  from base b
  join dup_groups d
    on d.person_key = b.person_key
   and d.department is not distinct from b.department
   and d.ppe_type = b.ppe_type
),
folded as (
  select k.keeper_id,
         coalesce(kp.issue_history, '[]'::jsonb) || coalesce((
           select jsonb_agg(snap order by ord_issue, ord_id)
           from (
             select jsonb_build_object(
                      'issue_date', lr.issue_date::text,
                      'expiry_date', lr.expiry_date::text,
                      'item_name', lr.item_name,
                      'size', lr.size,
                      'issued_by', lr.issued_by,
                      'condition', lr.condition,
                      'notes', lr.notes,
                      'status', lr.status,
                      'premature_failure', coalesce(lr.premature_failure, false),
                      'failure_reason', lr.failure_reason
                    ) as snap,
                    coalesce(lr.issue_date::text, '') as ord_issue,
                    lr.id as ord_id
             from ppe_records lr
             join ranked rk on rk.id = lr.id
             where rk.rn < rk.grp_n
               and rk.person_key = k.person_key
               and rk.department is not distinct from k.department
               and rk.ppe_type = k.ppe_type
           ) s
         ), '[]'::jsonb) as new_history,
         (
           select lr.employee_db_id
           from ppe_records lr
           join ranked rk on rk.id = lr.id
           where rk.rn < rk.grp_n
             and rk.person_key = k.person_key
             and rk.department is not distinct from k.department
             and rk.ppe_type = k.ppe_type
             and lr.employee_db_id is not null
           order by lr.id desc
           limit 1
         ) as loser_db_id
  from (
    select id as keeper_id, person_key, department, ppe_type
    from ranked
    where rn = grp_n
  ) k
  join ppe_records kp on kp.id = k.keeper_id
),
upd as (
  update ppe_records p
  set issue_history = f.new_history,
      employee_db_id = coalesce(p.employee_db_id, f.loser_db_id),
      updated_at = now()
  from folded f
  where p.id = f.keeper_id
  returning p.id
)
delete from ppe_records p
using ranked r
where p.id = r.id
  and r.rn < r.grp_n;
