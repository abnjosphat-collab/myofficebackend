-- Notification read state (PPE workflow redesign): per-account durable bell reads.
-- One row per (user, notification). The bell's notifications are derived from live
-- sources, so rows are just "seen" markers; the handler prunes each user to the
-- newest 500. Run once via scripts/apply_migration.py. RLS enabled, service-role only.

CREATE TABLE IF NOT EXISTS notification_reads (
    user_id UUID NOT NULL,
    notif_id TEXT NOT NULL,
    read_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, notif_id)
);

CREATE INDEX IF NOT EXISTS idx_notification_reads_user_recent
    ON notification_reads(user_id, read_at DESC);

ALTER TABLE notification_reads ENABLE ROW LEVEL SECURITY;
