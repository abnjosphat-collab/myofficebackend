-- Overtime timed-duplicate guard (PREPARED, NOT APPLIED).
--
-- The bulk-create endpoint reconciles in the application (check immediately
-- before insert, per person), which makes repeat and sequential concurrent
-- submits safe. The only remaining race is two truly simultaneous writers
-- on different instances both passing the check. This partial unique index
-- is the database backstop for live timed requests: one person cannot hold
-- two active requests covering the same date/start/end.
--
-- PREREQUISITE before applying: resolve the existing duplicate group(s).
-- At preparation time (28 Dec 2026) the hosted overtime table contained
-- exactly one live timed duplicate group (same coalesced identity, date,
-- start and end), so this index cannot build until that group is resolved
-- by the owner (edit/cancel one of the pair). Re-run the grouping count
-- before applying:
--
--   SELECT coalesce(employee_db_id::text, employee_id) AS person, date,
--          start_time, end_time, count(*)
--   FROM overtime
--   WHERE start_time IS NOT NULL AND end_time IS NOT NULL
--     AND lower(coalesce(status,'pending')) NOT IN ('rejected','cancelled')
--     AND coalesce(employee_db_id::text, employee_id) IS NOT NULL
--   GROUP BY 1, 2, 3, 4 HAVING count(*) > 1;
--
-- Times are cast to `time` so '17:00' and '17:00:00' collide correctly.
-- If any live row holds a non-time start/end string the cast fails the
-- build loudly; fix that row first (the grouping count above will surface
-- duplicates either way).
-- Hours-only rows (no window) are deliberately excluded: equal hours do
-- not prove the same shift (see the bulk-create reconciliation design).

CREATE UNIQUE INDEX IF NOT EXISTS overtime_live_timed_unique
    ON overtime (
        coalesce(employee_db_id::text, employee_id),
        date,
        (start_time::time),
        (end_time::time)
    )
    WHERE start_time IS NOT NULL
      AND end_time IS NOT NULL
      AND lower(coalesce(status, 'pending')) NOT IN ('rejected', 'cancelled')
      AND coalesce(employee_db_id::text, employee_id) IS NOT NULL;
