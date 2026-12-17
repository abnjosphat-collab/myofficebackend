-- ============================================================
-- Account shell preferences — run once against the MyOffice project
-- (via scripts/apply_migration.py). Additive only: one new JSONB
-- column on public.user_profiles holding the signed-in person's
-- app-shell customizations (favorites, manual quick actions,
-- dismissed quick-action suggestions, sidebar collapsed) so they
-- follow the account across browsers and devices instead of living
-- only in each browser's localStorage.
--
-- No existing column or row is changed or removed. The existing
-- "Users update own profile" RLS policy already covers this column
-- (own row, role unchanged), so no policy change is needed.
-- Rollback: ALTER TABLE public.user_profiles DROP COLUMN shell_preferences;
-- ============================================================

ALTER TABLE public.user_profiles
  ADD COLUMN IF NOT EXISTS shell_preferences JSONB NOT NULL DEFAULT '{}'::jsonb;

SELECT 'user_profiles.shell_preferences added.' AS result;
