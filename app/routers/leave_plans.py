"""
Leave Plans Router (Experimental B4) — forward planned leave by period.

Plans are plain CRUD rows (source 'plan' or 'roster'). The month endpoint unions
them with approved Leaves overlapping the range (source 'approved', read-only,
linked by leave_id) so the calendar shows the whole forward picture in one
bounded response. Approvals stay in the Leaves module; nothing here approves.
"""
from datetime import date, datetime
from typing import Optional, cast

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.crud_router import CrudRouter
from app.scope import apply_list_scope, person_ids_for
from app.supabase_client import supabase


class LeavePlanCreate(BaseModel):
    employee_id: str = Field(..., min_length=1)
    employee_name: str = Field(..., min_length=1)
    department: Optional[str] = None
    date_from: str = Field(..., min_length=1)
    date_to: str = Field(..., min_length=1)
    leave_type: str = Field("Annual leave")
    relieving_officer: Optional[str] = None
    note: Optional[str] = None
    source: str = Field("plan")


class LeavePlanUpdate(BaseModel):
    employee_name: Optional[str] = None
    department: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    leave_type: Optional[str] = None
    relieving_officer: Optional[str] = None
    note: Optional[str] = None
    source: Optional[str] = None


def _clean(data: dict) -> dict:
    for f in ("employee_name", "department", "relieving_officer", "note"):
        if data.get(f) == "":
            data[f] = None
    return data


def _before_create(data: dict) -> dict:
    data = _clean(data)
    now = datetime.utcnow().isoformat()
    data["created_at"] = now
    data["updated_at"] = now
    return data


def _before_update(data: dict) -> dict:
    data = _clean(data)
    data["updated_at"] = datetime.utcnow().isoformat()
    return data


router: APIRouter = CrudRouter(
    "leave_plans", LeavePlanCreate, LeavePlanUpdate,
    order_by="date_from",
    filters={"employee_id": "employee_id", "department": "department", "source": "source"},
    search_columns=["employee_name", "department", "relieving_officer"],
    default_limit=1000,
    not_found="Leave plan not found",
    before_create=_before_create,
    before_update=_before_update,
).router


@router.get("/month")
async def month_view(
    from_date: date = Query(..., alias="from"),
    to_date: date = Query(..., alias="to"),
    current_user: dict = Depends(get_current_user),
):
    """Plans overlapping [from, to] plus approved Leaves overlapping the same range,
    normalised to one entry shape. Date overlap is server-side on both tables, and
    a project-scoped viewer only sees their own people's rows (leaves go through
    the scope registry; plans filter on the same person set)."""
    person_ids = person_ids_for(supabase, current_user)
    plans = cast(list[dict], (
        supabase.table("leave_plans").select("*")
        .lte("date_from", to_date.isoformat()).gte("date_to", from_date.isoformat())
        .order("date_from").execute().data or []
    ))
    if person_ids is not None:
        allowed = person_ids.get("register", set())
        plans = [p for p in plans if str(p.get("employee_id")) in allowed]
    leaves_query = (
        supabase.table("leaves").select("id, employee_id, employee_name, leave_type, start_date, end_date, status")
        .eq("status", "approved")
        .lte("start_date", to_date.isoformat()).gte("end_date", from_date.isoformat())
    )
    leaves_query = apply_list_scope(leaves_query, current_user, "leaves", supabase, person_ids)
    leaves = cast(list[dict], leaves_query.order("start_date").execute().data or [])
    entries = [
        {
            "id": p["id"], "source": p.get("source") or "plan", "leave_id": None,
            "employee_id": p["employee_id"], "employee_name": p["employee_name"],
            "department": p.get("department"), "leave_type": p.get("leave_type") or "Annual leave",
            "date_from": p["date_from"], "date_to": p["date_to"],
            "relieving_officer": p.get("relieving_officer"), "note": p.get("note"),
        }
        for p in plans
    ] + [
        {
            "id": None, "source": "approved", "leave_id": lv["id"],
            "employee_id": lv["employee_id"], "employee_name": lv["employee_name"],
            "department": None, "leave_type": lv.get("leave_type") or "Leave",
            "date_from": lv["start_date"], "date_to": lv["end_date"],
            "relieving_officer": None, "note": None,
        }
        for lv in leaves
    ]
    entries.sort(key=lambda e: (str(e["date_from"]), str(e["employee_name"])))
    return {"from": from_date.isoformat(), "to": to_date.isoformat(), "entries": entries}
