# app/routers/holiday_coverage.py — holiday staffing confirmations.
# A confirmation records that a supervisor has confirmed the staffing PLAN for
# a date (who is expected to work). It is a plan fact only: confirming creates
# no hours, no overtime and no attendance. Actual attendance stays on the
# saved timesheets, shown separately by the client. One confirmation per
# person per date (unique index in the migration; pre-checked here so a
# double-click is a clean 409, never a second row). Rows are person-scoped on
# the register employee_id like the other people tables.
from datetime import datetime, date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import get_current_user, require_role
from app.db_helpers import get_or_404
from app.errors import server_error
from app.scope import apply_list_scope, assert_row_visible, person_ids_for, stamp_create, viewer_scope
from app.supabase_client import supabase, rows, one_row

router = APIRouter()

TABLE = "holiday_coverage_confirmations"


class CoverageConfirmCreate(BaseModel):
    coverage_date: str
    employee_id: str
    employee_name: str = ""
    section: str = ""


def _valid_date(value: str) -> str:
    text = (value or "").strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="Enter the coverage date.")


def _person(employee_id: str) -> dict:
    # employees has no `name` column (first/last only): selecting it fails the whole save.
    resp = supabase.table("employees").select("employee_id, first_name, last_name").eq("employee_id", employee_id).execute()
    person = one_row(resp)
    if person is None:
        raise HTTPException(status_code=422, detail="That employee is not on the Personnel register.")
    name = " ".join(p for p in [person.get("first_name"), person.get("last_name")] if p).strip()
    return {"employee_id": person["employee_id"], "employee_name": name}


@router.get("/")
async def list_coverage_confirmations(coverage_date: Optional[str] = None, section: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    try:
        q = supabase.table(TABLE).select("*")
        if coverage_date:
            q = q.eq("coverage_date", _valid_date(coverage_date))
        if section:
            q = q.eq("section", section)
        q = apply_list_scope(q, current_user, TABLE)
        return rows(q.order("created_at", desc=True).limit(500).execute())
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading holiday coverage confirmations")


@router.post("/", status_code=201)
async def confirm_coverage(body: CoverageConfirmCreate, current_user: dict = Depends(get_current_user)):
    try:
        coverage_date = _valid_date(body.coverage_date)
        employee_id = (body.employee_id or "").strip()
        if not employee_id:
            raise HTTPException(status_code=422, detail="Pick the employee to confirm.")
        if viewer_scope(current_user) is not None:
            stamp_create(current_user, TABLE, {"employee_id": employee_id},
                         supabase, person_ids_for(supabase, current_user))
        person = _person(employee_id)
        existing = one_row(
            supabase.table(TABLE).select("id").eq("coverage_date", coverage_date).eq("employee_id", person["employee_id"]).limit(1).execute()
        )
        if existing is not None:
            raise HTTPException(status_code=409, detail=f"{person['employee_name']} is already confirmed for {coverage_date}.")
        now = datetime.utcnow().isoformat()
        data = {
            **person,
            "coverage_date": coverage_date,
            "section": (body.section or "").strip(),
            "confirmed_by": current_user.get("name") or current_user.get("email") or "",
            "created_at": now,
            "updated_at": now,
        }
        created = one_row(supabase.table(TABLE).insert(data).execute())
        if created is None:
            raise HTTPException(status_code=500, detail="Failed to confirm coverage")
        return created
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Confirming holiday coverage")


@router.delete("/{confirmation_id}")
async def unconfirm_coverage(confirmation_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        doomed = get_or_404(supabase, TABLE, confirmation_id, detail="Coverage confirmation not found")
        assert_row_visible(current_user, TABLE, doomed, detail="Coverage confirmation not found")
        supabase.table(TABLE).delete().eq("id", confirmation_id).execute()
        return {"success": True, "message": "Coverage confirmation removed"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Removing holiday coverage confirmation")
