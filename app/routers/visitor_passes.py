# app/routers/visitor_passes.py — visitor gate passes.
# Today the gate pass is paper: it cannot be edited, found or reprinted.
# The register owns the lifecycle (draft -> issued for signatures -> signed
# copy filed). An issued pass is preserved; a revision is a new linked pass
# with a new reference. The signed copy itself is filed in Documents and
# matched by the pass reference printed on the paper. Host scope mirrors the
# Sage references rule (person-scoped on the stable Personnel row id).
import re
from datetime import datetime, date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import get_current_user, require_role
from app.db_helpers import get_or_404
from app.errors import server_error
from app.scope import apply_list_scope, assert_row_visible
from app.supabase_client import supabase, rows, one_row

router = APIRouter()

STATUSES = ("draft", "issued", "signed_filed", "closed")
# The lifecycle only moves forward: draft -> issued -> signed copy filed -> closed.
NEXT_STATUSES = {"draft": {"issued"}, "issued": {"signed_filed"}, "signed_filed": {"closed"}, "closed": set()}
TABLE = "visitor_passes"


class VisitorPassCreate(BaseModel):
    visitor_name: str
    visitor_company: str = ""
    host_employee_db_id: int
    purpose: str = ""
    visit_date: str
    time_in: str = ""
    time_out: str = ""
    revision_of: Optional[int] = None


class VisitorPassUpdate(BaseModel):
    visitor_name: Optional[str] = None
    visitor_company: Optional[str] = None
    host_employee_db_id: Optional[int] = None
    purpose: Optional[str] = None
    visit_date: Optional[str] = None
    time_in: Optional[str] = None
    time_out: Optional[str] = None
    status: Optional[str] = None
    signed_copy_ref: Optional[str] = None
    expected_updated_at: Optional[str] = None


def _valid_status(value: str) -> str:
    if value not in STATUSES:
        raise HTTPException(status_code=422, detail="Status must be draft, issued, signed copy filed or closed.")
    return value


def _host(db_id: int) -> dict:
    # employees has no `name` column (first/last only): selecting it fails the whole save.
    resp = supabase.table("employees").select("id, employee_id, first_name, last_name, section, department").eq("id", db_id).execute()
    person = one_row(resp)
    if person is None:
        raise HTTPException(status_code=422, detail="That host is not on the Personnel register.")
    name = " ".join(p for p in [person.get("first_name"), person.get("last_name")] if p).strip()
    return {
        "host_employee_db_id": person["id"],
        "host_employee_id": person.get("employee_id") or "",
        "host_name": name,
        "host_section": person.get("section") or person.get("department") or "",
    }


def _last_seq(year: int) -> int:
    resp = supabase.table(TABLE).select("pass_ref").like("pass_ref", f"VP-{year}-%").order("pass_ref", desc=True).limit(1).execute()
    found = one_row(resp)
    if not found:
        return 0
    m = re.search(r"-(\d+)$", found.get("pass_ref") or "")
    return int(m.group(1)) if m else 0


def _validate_visit_date(value: str) -> str:
    text = (value or "").strip()
    try:
        date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=422, detail="Enter the visit date.")
    return text


@router.get("/")
async def list_visitor_passes(status: Optional[str] = None, search: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    try:
        q = supabase.table(TABLE).select("*")
        if status:
            q = q.eq("status", _valid_status(status))
        q = apply_list_scope(q, current_user, TABLE)
        result = rows(q.order("created_at", desc=True).limit(200).execute())
        if search:
            needle = search.strip().lower()
            result = [r for r in result if needle in " ".join(str(r.get(k) or "") for k in ("pass_ref", "visitor_name", "visitor_company", "host_name")).lower()]
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading visitor gate passes")


@router.post("/")
async def create_visitor_pass(body: VisitorPassCreate, current_user: dict = Depends(get_current_user)):
    try:
        visitor = (body.visitor_name or "").strip()
        if not visitor:
            raise HTTPException(status_code=422, detail="Enter the visitor's name.")
        year = date.today().year
        now = datetime.utcnow().isoformat()
        data = {
            "pass_ref": f"VP-{year}-{_last_seq(year) + 1:04d}",
            **_host(body.host_employee_db_id),
            "visitor_name": visitor,
            "visitor_company": (body.visitor_company or "").strip(),
            "purpose": (body.purpose or "").strip(),
            "visit_date": _validate_visit_date(body.visit_date),
            "time_in": (body.time_in or "").strip(),
            "time_out": (body.time_out or "").strip(),
            "status": "draft",
            "signed_copy_ref": "",
            "revision_of": body.revision_of,
            "created_by": current_user.get("name") or current_user.get("email") or "",
            "created_at": now,
            "updated_at": now,
        }
        created = one_row(supabase.table(TABLE).insert(data).execute())
        if created is None:
            raise HTTPException(status_code=500, detail="Failed to prepare the gate pass")
        return created
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Preparing gate pass")


@router.patch("/{pass_id}")
async def update_visitor_pass(pass_id: int, update: VisitorPassUpdate, current_user: dict = Depends(get_current_user)):
    try:
        existing = get_or_404(supabase, TABLE, pass_id, detail="Gate pass not found")
        assert_row_visible(current_user, TABLE, existing, detail="Gate pass not found")
        update_data = update.model_dump(exclude_unset=True)
        expected = update_data.pop("expected_updated_at", None)
        if expected is not None and existing.get("updated_at") != expected:
            raise HTTPException(status_code=409, detail="This pass changed since you opened it. Reopen it and try again.")
        if "status" in update_data:
            update_data["status"] = _valid_status(update_data["status"])
        current_status = existing.get("status") or "draft"
        closing = set(update_data) == {"status"} and update_data.get("status") == "closed"
        if current_status == "signed_filed" and update_data and not closing:
            raise HTTPException(status_code=409, detail="A filed signed pass is preserved. Prepare a revision instead of editing it.")
        if current_status == "closed" and update_data:
            raise HTTPException(status_code=409, detail="A closed gate pass is preserved. Prepare a revision instead of editing it.")
        requested = update_data.get("status")
        if requested and requested != current_status and requested not in NEXT_STATUSES.get(current_status, set()):
            raise HTTPException(status_code=409, detail="A gate pass moves draft, then issued, then signed copy filed, then closed.")
        if update_data.get("status") == "signed_filed" and current_status == "issued" and not (update_data.get("signed_copy_ref") or existing.get("signed_copy_ref") or "").strip():
            raise HTTPException(status_code=422, detail="File the signed copy in Documents first, then record its reference.")
        if existing.get("status") == "issued" and update_data:
            # Once issued for signatures, identity fields are frozen.
            frozen = [k for k in ("visitor_name", "host_employee_db_id", "visit_date", "time_in") if k in update_data and str(update_data[k]) != str(existing.get(k, ""))]
            if frozen:
                raise HTTPException(status_code=409, detail="This pass is issued. Prepare a revision for identity changes.")
        if "visitor_name" in update_data:
            update_data["visitor_name"] = str(update_data["visitor_name"]).strip()
            if not update_data["visitor_name"]:
                raise HTTPException(status_code=422, detail="Enter the visitor's name.")
        if "visit_date" in update_data:
            update_data["visit_date"] = _validate_visit_date(str(update_data["visit_date"]))
        if update_data.get("host_employee_db_id") is not None:
            update_data.update(_host(int(update_data["host_employee_db_id"])))
        update_data["updated_at"] = datetime.utcnow().isoformat()
        supabase.table(TABLE).update(update_data).eq("id", pass_id).execute()
        return one_row(supabase.table(TABLE).select("*").eq("id", pass_id).execute())
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating gate pass")


@router.delete("/{pass_id}")
async def delete_visitor_pass(pass_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        doomed = get_or_404(supabase, TABLE, pass_id, detail="Gate pass not found")
        assert_row_visible(current_user, TABLE, doomed, detail="Gate pass not found")
        supabase.table(TABLE).delete().eq("id", pass_id).execute()
        return {"success": True, "message": "Gate pass deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting gate pass")
