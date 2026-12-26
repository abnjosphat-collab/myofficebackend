-- ============================================================
-- Let a signed-in person save their own shell preferences
-- Date: 2026-12-26. Additive only; run via scripts/apply_migration.py.
--
-- Why: supabase_migration_account_shell_preferences_2026-12-17.sql
-- added user_profiles.shell_preferences and assumed the existing
-- "Users update own profile" policy covered writes. It does cover
-- rows (own row, role unchanged), but the 2026-10-18 hardening
-- (supabase_migration_close_permissive_access.sql section B) had
-- revoked UPDATE on user_profiles from `authenticated` because the
-- frontend never updated profiles then. The shell-preferences saves
-- therefore failed with permission denied, the client swallowed the
-- failure, and favourites stayed browser-local (measured live
-- 2026-12-26: column present, 10 profiles, 0 with preferences).
--
-- Fix: column-level UPDATE on shell_preferences ONLY for
-- `authenticated`, still fenced by the own-row RLS policy below
-- (recreated identically so the grant cannot outlive its fence).
-- No other column becomes writable from the browser; role and
-- permissions stay backend-managed.
-- Rollback: REVOKE UPDATE (shell_preferences) ON public.user_profiles
--   FROM authenticated;
-- ============================================================

GRANT UPDATE (shell_preferences) ON TABLE public.user_profiles TO authenticated;

DROP POLICY IF EXISTS "Users update own profile" ON public.user_profiles;
CREATE POLICY "Users update own profile" ON public.user_profiles FOR UPDATE
  TO authenticated
  USING (auth.uid() = id)
  WITH CHECK (auth.uid() = id AND role = (SELECT role FROM public.user_profiles WHERE id = auth.uid()));

SELECT 'shell_preferences owner-update grant applied.' AS result;
