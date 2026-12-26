# backend/app/routers/admin.py — user list + role/permission management.
#
# This used to be handled entirely by the frontend calling Supabase directly
# (app/admin/page.tsx: `supabase.from('user_profiles').select/update(...)`),
# bypassing the backend — and therefore bypassing every auth check this
# session built. Moving it here means it goes through the same
# get_current_user/require_role gate as everything else, and this is now the
# one place that reads/writes user_profiles instead of the frontend doing it
# directly (matching lib/supabase.ts's own "all DB ops go through FastAPI"
# comment, which admin/page.tsx was the one exception to).
import json
import os
import urllib.request
import urllib.error
from typing import Any, Optional, cast
from fastapi import APIRouter, HTTPException, Depends, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from datetime import datetime, timezone
import logging

from app.supabase_client import supabase, SUPABASE_URL, SUPABASE_KEY
from app.auth import get_current_user, require_role, ROLE_ORDER, invalidate_user
from app.db_helpers import fetch_all_pages
from app.scope import SEPARATE_DEPARTMENTS
from app.module_access import ROUTER_MODULES
from app.rate_limit import limiter
from app.errors import server_error

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin", tags=["admin"])

TABLE = "user_profiles"
REQUESTS_TABLE = "password_reset_requests"

# Used to build the redirect link in invite/password-reset emails.
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://myofficefrontend.vercel.app")

# Effectively-permanent ban duration for "deactivate" — Supabase's admin API
# has no literal "forever" value, only a duration string. ~100 years.
BAN_FOREVER = "876000h"


class UserProfileUpdate(BaseModel):
    role: str


class LinkEmployeeRequest(BaseModel):
    employee_id: str


def _norm_email(value: Any) -> str:
    return str(value or "").strip().lower()


def _norm_name(value: Any) -> str:
    return " ".join(str(value or "").split()).lower()


def enrich_users(profiles: list, employees: list) -> list:
    """Attach each account's personnel link to its profile row: the register
    designation (resolved exactly like signing - email first, then a unique
    full-name match), the signature levels that designation may sign, and
    the matched register row id when the match is by email. Pure - the
    caller fetches both lists in one batched read each."""
    from app.signature_levels import can_sign

    by_email: dict = {}
    by_name: dict = {}
    for emp in employees:
        email = _norm_email(emp.get("email"))
        if email and email not in by_email:
            by_email[email] = emp
        full = _norm_name(f"{emp.get('first_name') or ''} {emp.get('last_name') or ''}")
        if full:
            by_name.setdefault(full, []).append(emp)

    enriched = []
    for profile in profiles:
        row = dict(profile)
        designation = None
        linked_id = None
        email = _norm_email(profile.get("email"))
        match = by_email.get(email) if email else None
        if match and match.get("designation"):
            designation = str(match["designation"])
            linked_id = match.get("id")
        else:
            name = _norm_name(profile.get("full_name"))
            candidates = [e for e in by_name.get(name, []) if e.get("designation")] if name else []
            if len(candidates) == 1:
                designation = str(candidates[0]["designation"])
        row["designation"] = designation
        row["signable_levels"] = [lvl for lvl in (1, 2, 3) if designation and can_sign(lvl, designation)]
        row["linked_employee_id"] = linked_id
        enriched.append(row)
    return enriched


def _fetch_employees_for_linking() -> list:
    return fetch_all_pages(
        lambda start, end: supabase.table("employees")
        .select("id,email,first_name,last_name,designation")
        .order("id", desc=False).range(start, end).execute()
    )


class InviteUserRequest(BaseModel):
    email: str
    role: str = "user"


class SetActiveRequest(BaseModel):
    active: bool


class SetScopeRequest(BaseModel):
    # The section this account is limited to — must match the section name on
    # the data itself (e.g. "Projects"). Null/"" lifts the limit entirely.
    scope: Optional[str] = None
    # A department limit instead (e.g. "Mining"): stored as
    # {"department": name}. Give a section or a department, not both. The
    # field you name wins; null/"" for it clears the limit. A field you omit
    # leaves that part of the limit as it is.
    department: Optional[str] = None
    # Module hrefs the account may use (e.g. ["/employees", "/ppe"]).
    # Omitted leaves them as they are; null clears to full module access;
    # [] is an explicit empty limit (no modules). Unknown hrefs are refused.
    modules: Optional[list[str]] = None


class PasswordResetAsk(BaseModel):
    email: str


def _load_target_for_self_admin_check(user_id: str) -> dict:
    """Fetch id/role/email and raise 404 if missing — shared by every
    endpoint below that needs the same self/super_admin protection lookup
    update_user already does."""
    existing = supabase.table(TABLE).select("id,role,email").eq("id", user_id).execute()
    if not existing.data:
        raise HTTPException(status_code=404, detail=f"User {user_id} not found")
    return existing.data[0]


def _assert_may_act_on(caller_role: str, caller_id: str, target: dict, action: str):
    """Same rule as update_user's role-change guard, generalized to any
    admin action on another user: a plain admin can act on anyone except a
    super_admin or themselves; only a super_admin can do those."""
    is_self = target["id"] == caller_id
    if caller_role != "super_admin" and (target["role"] == "super_admin" or is_self):
        raise HTTPException(status_code=403, detail=f"Only a super_admin can {action} a super_admin or themselves.")


def _auth_admin_request(method: str, path: str) -> tuple[int, Any]:
    """One call to the Supabase Auth Admin API (service key, never the
    caller's JWT). supabase-py 2.22 only exposes factor management as
    private methods, so this goes over plain HTTPS instead of depending on
    SDK internals. Raises HTTPException 502/500 on transport failure —
    never leaks the key in the message."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise HTTPException(status_code=500, detail="Supabase is not configured.")
    req = urllib.request.Request(
        SUPABASE_URL.rstrip("/") + path,
        headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as http_error:
        upstream_status = http_error.code  # a number only: nothing from the response body reaches the person
        raise HTTPException(status_code=502, detail=f"Auth admin call failed (HTTP {upstream_status}).")
    except Exception as e:
        logger.error(f"Auth admin call {method} {path} failed: {e}")
        raise HTTPException(status_code=502, detail="Auth admin call failed.")


@router.get("/users")
async def list_users(current_user: dict = Depends(require_role("admin"))):
    """List every user profile with its personnel link — admin+ only."""
    try:
        def _load():
            profiles = fetch_all_pages(
                lambda start, end: supabase.table(TABLE).select("*")
                .order("created_at", desc=False).order("id", desc=False).range(start, end).execute()
            )
            return enrich_users(profiles, _fetch_employees_for_linking())

        return await run_in_threadpool(_load)
    except Exception as e:
        logger.error(f"Error listing users: {e}")
        raise server_error(e, "Loading users")


def _load_profile(user_id: str) -> dict:
    resp = supabase.table(TABLE).select("*").eq("id", user_id).limit(1).execute()
    rows: list[Any] = list(resp.data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="User not found.")
    return rows[0]


@router.post("/users/{user_id}/link-employee")
async def link_employee(
    user_id: str,
    body: LinkEmployeeRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Link an account to a personnel register row by copying the account's
    email onto that row - the same tie every signing resolution uses. An
    email already held by a different register row is refused, never
    guessed over."""
    def _link():
        profile = _load_profile(user_id)
        email = _norm_email(profile.get("email"))
        if not email:
            raise HTTPException(status_code=422, detail="This account has no email to link with.")
        emp_resp = (
            supabase.table("employees").select("id,email,first_name,last_name,designation")
            .eq("id", body.employee_id).limit(1).execute()
        )
        employees = emp_resp.data or []
        if not employees:
            raise HTTPException(status_code=404, detail="Employee record not found.")
        holders: list[Any] = list((
            supabase.table("employees").select("id").ilike("email", email).execute()
        ).data or [])
        if any(str(h["id"]) != str(body.employee_id) for h in holders):
            raise HTTPException(
                status_code=409,
                detail="That email already belongs to a different employee record. "
                       "Clear it there first, or link that record instead.",
            )
        supabase.table("employees").update({"email": profile.get("email")}) \
            .eq("id", body.employee_id).execute()
        everyone = _fetch_employees_for_linking()
        return enrich_users([profile], everyone)[0]

    return await run_in_threadpool(_link)


@router.post("/users/{user_id}/unlink-employee")
async def unlink_employee(
    user_id: str,
    current_user: dict = Depends(require_role("admin")),
):
    """Clear the account email from whichever register row holds it."""
    def _unlink():
        profile = _load_profile(user_id)
        email = _norm_email(profile.get("email"))
        if email:
            holders: list[Any] = list((
                supabase.table("employees").select("id").ilike("email", email).execute()
            ).data or [])
            for holder in holders:
                supabase.table("employees").update({"email": None}).eq("id", holder["id"]).execute()
        return enrich_users([profile], _fetch_employees_for_linking())[0]

    return await run_in_threadpool(_unlink)


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    updated: UserProfileUpdate,
    current_user: dict = Depends(require_role("admin")),
):
    """
    Update a user's role/permissions. Mirrors the frontend's original
    `canEdit` rule (app/admin/page.tsx): a plain admin can edit anyone
    EXCEPT a super_admin or themselves — only a super_admin can do those,
    and only a super_admin can promote someone TO super_admin.
    """
    caller_role = current_user["role"]

    try:
        existing = supabase.table(TABLE).select("id,role").eq("id", user_id).execute()
        if not existing.data:
            raise HTTPException(status_code=404, detail=f"User {user_id} not found")
        target_role = existing.data[0]["role"]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Looking up user")

    is_self = user_id == current_user["user_id"]
    if caller_role != "super_admin":
        if target_role == "super_admin" or is_self:
            raise HTTPException(status_code=403, detail="Only a super_admin can edit a super_admin or their own role.")
        if updated.role == "super_admin":
            raise HTTPException(status_code=403, detail="Only a super_admin can grant super_admin.")

    if updated.role not in ROLE_ORDER:
        raise HTTPException(status_code=400, detail=f"Invalid role '{updated.role}'.")

    try:
        result = supabase.table(TABLE).update({
            "role": updated.role,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", user_id).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="No data returned after update")
        invalidate_user(user_id)
        return result.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating user {user_id}: {e}")
        raise server_error(e, "Updating user")


@router.post("/users/invite")
async def invite_user(body: InviteUserRequest, current_user: dict = Depends(require_role("admin"))):
    """Create a new Supabase Auth user and email them an invite link. The
    on_auth_user_created trigger creates their user_profiles row (role='user'
    by default) — this only needs to bump the role afterward if a different
    starting role was requested."""
    caller_role = current_user["role"]
    if body.role not in ROLE_ORDER:
        raise HTTPException(status_code=400, detail=f"Invalid role '{body.role}'.")
    if body.role in ("admin", "super_admin") and caller_role != "super_admin":
        raise HTTPException(status_code=403, detail="Only a super_admin can invite someone directly as admin/super_admin.")

    try:
        result = supabase.auth.admin.invite_user_by_email(
            body.email, {"redirect_to": f"{FRONTEND_URL}/auth/callback"}
        )
    except Exception as e:
        logger.error(f"Error inviting {body.email}: {e}")
        raise server_error(e, "Sending invite")

    if not result.user:
        raise HTTPException(status_code=500, detail="Invite sent but no user record returned")

    if body.role != "user":
        try:
            supabase.table(TABLE).update({"role": body.role}).eq("id", result.user.id).execute()
        except Exception as e:
            # The invite already went out and the auth user exists — surface this as a
            # distinct warning rather than a full failure, since retrying the whole
            # invite would send a second email for what's really just a role bump.
            logger.error(f"Invited {body.email} but failed to set role={body.role}: {e}")
            raise HTTPException(status_code=207, detail="Invited, but the role could not be set. Set it from the Admin page.")

    return {"id": result.user.id, "email": body.email, "role": body.role}


@router.patch("/users/{user_id}/active")
async def set_user_active(
    user_id: str,
    body: SetActiveRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Deactivate (ban sign-in) or reactivate a user. Reversible — deliberately
    not a delete, so nothing elsewhere that references this user_id (approvals,
    created_by fields, etc.) is orphaned."""
    target = _load_target_for_self_admin_check(user_id)
    _assert_may_act_on(current_user["role"], current_user["user_id"], target, "deactivate")

    try:
        supabase.auth.admin.update_user_by_id(
            user_id, {"ban_duration": "none" if body.active else BAN_FOREVER}
        )
    except Exception as e:
        logger.error(f"Error setting ban state for {user_id}: {e}")
        raise server_error(e, "Updating sign-in access")

    try:
        result = supabase.table(TABLE).update({
            "is_active": body.active,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", user_id).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="No data returned after update")
        invalidate_user(user_id)
        return result.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating is_active for {user_id}: {e}")
        raise server_error(e, "Updating user")


@router.patch("/users/{user_id}/scope")
async def set_user_scope(
    user_id: str,
    body: SetScopeRequest,
    current_user: dict = Depends(require_role("admin")),
):
    """Limit an account to one section or department, and/or its modules.

    The scope limit lives in user_profiles.permissions.scope and is enforced
    by the server on every scoped read; modules (default: every module) live
    in permissions.modules. Same self/super_admin guard as every other admin
    action on a user, and the auth cache is dropped so the change bites on
    the very next request."""
    target = _load_target_for_self_admin_check(user_id)
    _assert_may_act_on(current_user["role"], current_user["user_id"], target, "change the limits of")

    fields = body.model_fields_set
    scope: Any = (body.scope or "").strip() or None
    department = (body.department or "").strip() or None
    if scope and department:
        raise HTTPException(status_code=400, detail="Give a section or a department, not both.")
    if department is not None:
        if len(department) > 64:
            raise HTTPException(status_code=400, detail="Department scope is too long (max 64 characters).")
        canonical = next((s for s in SEPARATE_DEPARTMENTS if s.lower() == department.lower()), None)
        if canonical is None:
            raise HTTPException(status_code=400, detail=f"Unknown department '{department}'. Allowed: {', '.join(SEPARATE_DEPARTMENTS)}.")
        department = canonical
    if "modules" in fields and body.modules is not None:
        known = {m for m in ROUTER_MODULES.values() if m}
        bad = [m for m in body.modules if not isinstance(m, str) or m not in known]
        if bad:
            raise HTTPException(status_code=400, detail=f"Unknown module(s): {', '.join(str(b) for b in bad[:5])}.")
    if scope is not None and len(scope) > 64:
        raise HTTPException(status_code=400, detail="Section scope is too long (max 64 characters).")

    try:
        existing = supabase.table(TABLE).select("permissions").eq("id", user_id).execute()
        first_row = cast(dict, existing.data[0]) if existing.data else {}
        permissions = first_row.get("permissions") or {}
        if not isinstance(permissions, dict):
            permissions = {}
        if "scope" in fields or "department" in fields:
            # The named limit wins; a blank value for it clears the limit.
            # Assigning through `scope` reuses the legacy tail below, which
            # stores whatever it holds (section string or department object).
            if department:
                scope = {"department": department}
            if scope is None:
                permissions.pop("scope", None)
            else:
                permissions["scope"] = scope
        if "modules" in fields:
            if body.modules is None:
                permissions.pop("modules", None)
            else:
                permissions["modules"] = [m for m in body.modules if isinstance(m, str)]
        result = supabase.table(TABLE).update({
            "permissions": permissions,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", user_id).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="No data returned after update")
        invalidate_user(user_id)
        return result.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating scope for {user_id}: {e}")
        raise server_error(e, "Updating account limits")


@router.post("/users/{user_id}/reset-password")
async def send_password_reset(user_id: str, current_user: dict = Depends(require_role("admin"))):
    """Email the user a password-reset link. Uses the standard (non-admin)
    reset_password_for_email call — no elevated privilege needed for this
    specific action, it's the same thing a "forgot password" self-service
    flow would trigger."""
    target = _load_target_for_self_admin_check(user_id)
    _assert_may_act_on(current_user["role"], current_user["user_id"], target, "reset the password of")

    try:
        supabase.auth.reset_password_for_email(
            target["email"], {"redirect_to": f"{FRONTEND_URL}/auth/callback"}
        )
    except Exception as e:
        logger.error(f"Error sending password reset to {target['email']}: {e}")
        raise server_error(e, "Sending password reset")

    # The emailed link is the reset the user asked for — clear their pending
    # ask so the admin bell stops showing it. Bookkeeping only: the email
    # already went out, so a failure here logs loudly but is not a 500.
    try:
        supabase.table(REQUESTS_TABLE).update({
            "status": "done",
            "resolved_at": datetime.now(timezone.utc).isoformat(),
        }).eq("source", "myoffice").eq("identifier", target["email"].strip().lower()).eq("status", "pending").execute()
    except Exception as e:
        logger.error(f"Reset email sent to {target['email']} but the pending request could not be cleared: {e}")

    return {"ok": True}


@router.post("/password-reset-requests")
@limiter.limit("5/minute")
async def request_password_reset(request: Request, body: PasswordResetAsk):
    """Public: a signed-out user asks an admin for a reset. Deliberately no
    auth gate — the caller can't sign in. Records one pending row per email
    (a repeat while one is pending is a no-op) and always answers ok, so the
    response never reveals whether an address has an account."""
    email = (body.email or "").strip().lower()
    if not email or "@" not in email:
        return {"ok": True}
    try:
        known = supabase.table(TABLE).select("id").eq("email", email).execute()
        if not known.data:
            return {"ok": True}
        existing = supabase.table(REQUESTS_TABLE).select("id").eq("source", "myoffice").eq("identifier", email).eq("status", "pending").execute()
        if existing.data:
            return {"ok": True}
        supabase.table(REQUESTS_TABLE).insert({"source": "myoffice", "identifier": email, "status": "pending"}).execute()
    except Exception as e:
        logger.error(f"Error recording password reset request: {e}")
    return {"ok": True}


@router.get("/password-reset-requests")
async def list_password_reset_requests(status: str = "pending", current_user: dict = Depends(require_role("admin"))):
    """Pending reset asks for the admin bell. Admin+ only."""
    if status not in ("pending", "done"):
        raise HTTPException(status_code=400, detail="status must be 'pending' or 'done'.")
    try:
        result = supabase.table(REQUESTS_TABLE).select("*").eq("source", "myoffice").eq("status", status).order("created_at", desc=False).execute()
        return result.data or []
    except Exception as e:
        logger.error(f"Error listing password reset requests: {e}")
        raise server_error(e, "Loading password reset requests")


@router.delete("/users/{user_id}/factors")
async def reset_mfa_factors(user_id: str, current_user: dict = Depends(require_role("admin"))):
    """Remove every MFA factor from the target's account — the recovery path
    when someone loses their authenticator and is locked out. Same
    self/super_admin protection as every other admin action on a user."""
    target = _load_target_for_self_admin_check(user_id)
    _assert_may_act_on(current_user["role"], current_user["user_id"], target, "reset two-factor sign-in for")

    _status, listed = await run_in_threadpool(
        _auth_admin_request, "GET", f"/auth/v1/admin/users/{user_id}/factors"
    )
    factor_ids: list[str] = []
    if isinstance(listed, dict):
        for group in listed.values():
            if isinstance(group, list):
                factor_ids.extend(f["id"] for f in group if isinstance(f, dict) and f.get("id"))
    for factor_id in factor_ids:
        await run_in_threadpool(
            _auth_admin_request, "DELETE", f"/auth/v1/admin/users/{user_id}/factors/{factor_id}"
        )
    invalidate_user(user_id)
    return {"ok": True, "removed": len(factor_ids)}
