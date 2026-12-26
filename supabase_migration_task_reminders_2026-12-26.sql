-- ============================================================
-- Alarm reminders on the Events & Tasks board
-- Date: 2026-12-26. Additive only; run via scripts/apply_migration.py.
--
-- reminder_at is when the board should raise the alarm for that item.
-- The frontend watcher polls GET /api/tasks-events/due-reminders for
-- pending items whose reminder time has arrived (manager accounts only,
-- same gate as the whole router) and sounds an alarm until the user
-- marks the item complete, snoozes it (reminder_at moves forward), or
-- dismisses this firing. NULL means no reminder.
--
-- Rollback: drop the column (and the index).
-- ============================================================

ALTER TABLE public.tasks_events
  ADD COLUMN IF NOT EXISTS reminder_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS tasks_events_reminder_due_idx
  ON public.tasks_events (status, reminder_at);

SELECT 'reminder_at column added to tasks_events.' AS result;
