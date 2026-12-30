from fastapi import APIRouter, HTTPException, Request, Depends, Response
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime, date
from app.supabase_client import supabase, rows, one_row
from app.auth import get_current_user, require_role
from app.aggregation import count_by
from app.db_helpers import apply_date_range, get_or_404
from app.concurrency import assert_unchanged
from app.scope import apply_list_scope, assert_row_visible, stamp_create, viewer_scope
from app.errors import server_error
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

# ============= Pydantic Models (match SQL) =============
class RequisitionItemCreate(BaseModel):
    description: str
    cost_per_unit: float
    quantity: int
    reason: Optional[str] = None

class RequisitionCreate(BaseModel):
    date: date
    requester: str
    section: str
    required_for: Optional[str] = None
    priority: str
    status: str
    requisition_number: str
    notes: Optional[str] = None
    # Line items are no longer recorded (owner, 30 Dec 2026): optional, defaults empty.
    # Existing records keep whatever items they already have.
    items: List[RequisitionItemCreate] = []

class RequisitionUpdate(BaseModel):
    date: Optional[date] = None
    requester: Optional[str] = None
    section: Optional[str] = None
    required_for: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    requisition_number: Optional[str] = None
    notes: Optional[str] = None
    items: Optional[List[RequisitionItemCreate]] = None
    # Optimistic concurrency: the updated_at the editor opened (popped before every write).
    expected_updated_at: Optional[str] = None

# ============= Sage references (companion lookup records) =============
# A Sage reference is a lookup record, not a procurement requisition: it has no
# line items, cost or workflow status, so it lives in its own table behind this
# router instead of faking requisition fields. The Sage number is globally
# unique (normalised trim+upper, enforced by a partial unique index in
# supabase_migration_sage_references_2026-12-28.sql); the signed flag is only
# the clerk's observation, distinct from any signature or procurement status.
class SageReferenceCreate(BaseModel):
    requester_employee_db_id: int
    items_text: str
    sage_number: str
    signed: bool = False

class SageReferenceUpdate(BaseModel):
    requester_employee_db_id: Optional[int] = None
    items_text: Optional[str] = None
    sage_number: Optional[str] = None
    signed: Optional[bool] = None
    expected_updated_at: Optional[str] = None

def _sage_norm(value: str) -> str:
    return (value or "").strip().upper()

def _sage_person(db_id: int) -> dict:
    # employees has no `name` column (first/last only): selecting it fails the whole save.
    resp = supabase.table("employees").select("id, employee_id, first_name, last_name, section, department").eq("id", db_id).execute()
    person = one_row(resp)
    if person is None:
        raise HTTPException(status_code=422, detail="That requester is not on the Personnel register.")
    name = " ".join(p for p in [person.get("first_name"), person.get("last_name")] if p).strip()
    return {
        "requester_employee_db_id": person["id"],
        "requester_employee_id": person.get("employee_id") or "",
        "requester_name": name,
        "requester_section": person.get("section") or person.get("department") or "",
    }

def _sage_conflict(sage_number: str, exclude_id: Optional[int] = None) -> Optional[dict]:
    q = supabase.table("requisition_sage_references").select("id, sage_number, requester_name").ilike("sage_number", sage_number.strip())
    if exclude_id is not None:
        q = q.neq("id", exclude_id)
    found = one_row(q.execute())
    if found is not None and _sage_norm(found.get("sage_number") or "") == _sage_norm(sage_number):
        return found
    return None

@router.get("/sage-references/check")
async def check_sage_reference(sage_number: str, current_user: dict = Depends(get_current_user)):
    try:
        found = _sage_conflict(sage_number)
        if found is None:
            return {"exists": False}
        return {"exists": True, "id": found["id"], "sage_number": found.get("sage_number"), "requester_name": found.get("requester_name")}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Checking Sage reference")

@router.get("/sage-references")
async def get_sage_references(search: Optional[str] = None, signed: Optional[bool] = None, current_user: dict = Depends(get_current_user)):
    try:
        q = supabase.table("requisition_sage_references").select("*")
        if signed is not None:
            q = q.eq("signed", signed)
        q = apply_list_scope(q, current_user, "requisition_sage_references")
        result = rows(q.order("created_at", desc=True).limit(200).execute())
        if search:
            needle = search.strip().lower()
            result = [r for r in result if needle in " ".join(str(r.get(k) or "") for k in ("requester_name", "requester_employee_id", "sage_number", "items_text")).lower()]
        return result
    except Exception as e:
        raise server_error(e, "Loading Sage references")

@router.post("/sage-references")
async def create_sage_reference(body: SageReferenceCreate, current_user: dict = Depends(get_current_user)):
    try:
        items_text = (body.items_text or "").strip()
        sage_number = (body.sage_number or "").strip()
        if not items_text:
            raise HTTPException(status_code=422, detail="Enter the items or the reason for the request.")
        if not sage_number:
            raise HTTPException(status_code=422, detail="Paste the requisition number issued by Sage.")
        if _sage_conflict(sage_number) is not None:
            raise HTTPException(status_code=409, detail=f"Sage requisition '{sage_number}' is already recorded. Find it in the list instead of adding it again.")
        now = datetime.utcnow().isoformat()
        data = {
            **_sage_person(body.requester_employee_db_id),
            "items_text": items_text,
            "sage_number": sage_number,
            "signed": bool(body.signed),
            "created_by": current_user.get("name") or current_user.get("email") or "",
            "created_at": now,
            "updated_at": now,
        }
        created = one_row(supabase.table("requisition_sage_references").insert(data).execute())
        if created is None:
            raise HTTPException(status_code=500, detail="Failed to save the Sage reference")
        return created
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Saving Sage reference")

@router.patch("/sage-references/{ref_id}")
async def update_sage_reference(ref_id: int, update: SageReferenceUpdate, current_user: dict = Depends(get_current_user)):
    try:
        existing = get_or_404(supabase, "requisition_sage_references", ref_id, detail="Sage reference not found")
        assert_row_visible(current_user, "requisition_sage_references", existing, detail="Sage reference not found")
        update_data = update.model_dump(exclude_unset=True)
        assert_unchanged(existing, update_data.pop("expected_updated_at", None))
        if update_data.get("sage_number") is not None:
            sage_number = str(update_data["sage_number"]).strip()
            if not sage_number:
                raise HTTPException(status_code=422, detail="Paste the requisition number issued by Sage.")
            if _sage_conflict(sage_number, exclude_id=ref_id) is not None:
                raise HTTPException(status_code=409, detail=f"Sage requisition '{sage_number}' is already recorded.")
            update_data["sage_number"] = sage_number
        if update_data.get("items_text") is not None:
            update_data["items_text"] = str(update_data["items_text"]).strip()
            if not update_data["items_text"]:
                raise HTTPException(status_code=422, detail="Enter the items or the reason for the request.")
        if update_data.get("requester_employee_db_id") is not None:
            update_data.update(_sage_person(int(update_data["requester_employee_db_id"])))
        if viewer_scope(current_user) is not None:
            assert_row_visible(current_user, "requisition_sage_references", {**existing, **update_data}, detail="Sage reference not found")
        update_data["updated_at"] = datetime.utcnow().isoformat()
        supabase.table("requisition_sage_references").update(update_data).eq("id", ref_id).execute()
        return one_row(supabase.table("requisition_sage_references").select("*").eq("id", ref_id).execute())
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating Sage reference")

@router.delete("/sage-references/{ref_id}")
async def delete_sage_reference(ref_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        doomed = get_or_404(supabase, "requisition_sage_references", ref_id, detail="Sage reference not found")
        assert_row_visible(current_user, "requisition_sage_references", doomed, detail="Sage reference not found")
        supabase.table("requisition_sage_references").delete().eq("id", ref_id).execute()
        return {"success": True, "message": "Sage reference deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting Sage reference")

# ============= HEALTH CHECK =============
@router.get("/health")
async def health_check(response: Response):
    try:
        supabase.table("requisitions").select("id").limit(1).execute()
        return {
            "status": "healthy",
            "service": "requisitions",
            "database": "connected",
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        logger.error(f"Requisitions health check failed: {e}")
        # Status only — the exception text stays in the server log, never in
        # the response.
        response.status_code = 503
        return {
            "status": "unhealthy",
            "service": "requisitions",
            "database": "disconnected",
            "timestamp": datetime.utcnow().isoformat()
        }

# ============= CREATE (handles both / and no trailing slash) =============
@router.post("")
@router.post("/")
async def create_requisition(requisition: RequisitionCreate, request: Request = None, current_user: dict = Depends(get_current_user)):
    logger.info(f"Creating requisition {requisition.requisition_number} for {requisition.requester} ({len(requisition.items)} items)")

    try:
        # Check unique requisition_number
        num_q = supabase.table("requisitions").select("id").eq("requisition_number", requisition.requisition_number)
        existing = apply_list_scope(num_q, current_user, "requisitions").execute()
        if one_row(existing) is not None:
            raise HTTPException(status_code=400, detail=f"Requisition number '{requisition.requisition_number}' already exists")

        now = datetime.utcnow().isoformat()
        requisition_data = {
            "date": requisition.date.isoformat(),
            "requester": requisition.requester,
            "section": requisition.section,
            "required_for": requisition.required_for,
            "priority": requisition.priority,
            "status": requisition.status,
            "requisition_number": requisition.requisition_number,
            "notes": requisition.notes,
            "created_at": now,
            "updated_at": now
        }

        requisition_data = stamp_create(current_user, "requisitions", requisition_data)
        req_response = supabase.table("requisitions").insert(requisition_data).execute()
        new_requisition = one_row(req_response)
        if new_requisition is None:
            raise HTTPException(status_code=500, detail="Failed to create requisition")

        requisition_id = new_requisition['id']

        if requisition.items:
            items_data = [
                {
                    "requisition_id": requisition_id,
                    "description": item.description,
                    "cost_per_unit": item.cost_per_unit,
                    "quantity": item.quantity,
                    "reason": item.reason,
                    "created_at": now
                }
                for item in requisition.items
            ]
            items_response = supabase.table("requisition_items").insert(items_data).execute()
            new_requisition['requisition_items'] = rows(items_response)
        else:
            new_requisition['requisition_items'] = []

        # Add line number for UI convenience
        count_q = apply_list_scope(supabase.table("requisitions").select("id"), current_user, "requisitions")
        all_reqs = count_q.execute()
        new_requisition['line_number'] = len(rows(all_reqs))

        logger.info(f"Successfully created requisition {requisition_id}")
        return new_requisition

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating requisition: {e}")
        raise server_error(e, "Creating requisition")

# ============= GET ALL (handles both / and no trailing slash) =============
@router.get("")
@router.get("/")
async def get_requisitions(
    request: Request = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    section: Optional[str] = None,
    requester: Optional[str] = None,
    search: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    current_user: dict = Depends(get_current_user)
):
    try:
        query = supabase.table("requisitions").select("*, requisition_items(*)")

        if status and status != 'all':
            query = query.eq("status", status)
        if priority and priority != 'all':
            query = query.eq("priority", priority)
        if section and section != 'all':
            query = query.eq("section", section)
        if requester and requester != 'all':
            query = query.eq("requester", requester)
        query = apply_date_range(query, "date", date_from.isoformat() if date_from else None, date_to.isoformat() if date_to else None)
        query = apply_list_scope(query, current_user, "requisitions")

        response = query.order("created_at", desc=True).execute()
        requisitions = rows(response)

        for idx, req in enumerate(requisitions, 1):
            req['line_number'] = idx

        return requisitions

    except Exception as e:
        raise server_error(e, "Loading requisitions")

# ============= GET SINGLE =============
@router.get("/{requisition_id}")
async def get_requisition(requisition_id: int, current_user: dict = Depends(get_current_user)):
    try:
        response = supabase.table("requisitions").select("*, requisition_items(*)").eq("id", requisition_id).execute()
        requisition = one_row(response)
        if requisition is None:
            raise HTTPException(status_code=404, detail="Requisition not found")
        assert_row_visible(current_user, "requisitions", requisition, detail="Requisition not found")
        count_q = apply_list_scope(supabase.table("requisitions").select("id"), current_user, "requisitions")
        all_reqs = count_q.execute()
        for idx, req in enumerate(sorted(rows(all_reqs), key=lambda x: x['id']), 1):
            if req['id'] == requisition_id:
                requisition['line_number'] = idx
                break
        return requisition
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading requisition")

# ============= UPDATE =============
@router.patch("/{requisition_id}")
async def update_requisition(requisition_id: int, update: RequisitionUpdate, current_user: dict = Depends(get_current_user)):
    try:
        existing = get_or_404(supabase, "requisitions", requisition_id, detail="Requisition not found")
        assert_row_visible(current_user, "requisitions", existing, detail="Requisition not found")

        if update.requisition_number:
            num_q = supabase.table("requisitions").select("id").eq("requisition_number", update.requisition_number).neq("id", requisition_id)
            conflict = apply_list_scope(num_q, current_user, "requisitions").execute()
            if one_row(conflict) is not None:
                raise HTTPException(status_code=400, detail=f"Requisition number '{update.requisition_number}' already exists")

        # exclude_unset, not a None-filter: an explicitly-sent null must clear the
        # field (e.g. required_for, notes), not be silently dropped like the old
        # per-field `is not None` checks here did. See work_orders (backend edec24a).
        update_data = update.model_dump(exclude_unset=True)
        update_data.pop('items', None)  # items is a separate table, handled below
        assert_unchanged(existing, update_data.pop('expected_updated_at', None))
        if update_data.get('date') is not None:
            update_data['date'] = update_data['date'].isoformat()

        if viewer_scope(current_user) is not None:
            merged = {**existing, **update_data}
            assert_row_visible(current_user, "requisitions", merged, detail="Requisition not found")
        if update_data:
            update_data['updated_at'] = datetime.utcnow().isoformat()
            supabase.table("requisitions").update(update_data).eq("id", requisition_id).execute()

        if update.items is not None:
            # Replace items
            supabase.table("requisition_items").delete().eq("requisition_id", requisition_id).execute()
            if update.items:
                now = datetime.utcnow().isoformat()
                items_data = [
                    {
                        "requisition_id": requisition_id,
                        "description": item.description,
                        "cost_per_unit": item.cost_per_unit,
                        "quantity": item.quantity,
                        "reason": item.reason,
                        "created_at": now
                    }
                    for item in update.items
                ]
                supabase.table("requisition_items").insert(items_data).execute()

        response = supabase.table("requisitions").select("*, requisition_items(*)").eq("id", requisition_id).execute()
        return one_row(response)

    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating requisition")

# ============= DELETE =============
@router.delete("/{requisition_id}")
async def delete_requisition(requisition_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        doomed = get_or_404(supabase, "requisitions", requisition_id, detail="Requisition not found")
        assert_row_visible(current_user, "requisitions", doomed, detail="Requisition not found")
        supabase.table("requisition_items").delete().eq("requisition_id", requisition_id).execute()
        supabase.table("requisitions").delete().eq("id", requisition_id).execute()
        return {"success": True, "message": "Requisition deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting requisition")

# ============= DAILY TOTAL =============
@router.get("/daily-total/{date}")
async def get_daily_total(date: date, current_user: dict = Depends(get_current_user)):
    try:
        reqs_q = apply_list_scope(supabase.table("requisitions").select("id").eq("date", date.isoformat()), current_user, "requisitions")
        reqs = reqs_q.execute()
        ids = [r['id'] for r in rows(reqs)]
        if not ids:
            return {"date": date.isoformat(), "total": 0}
        items = supabase.table("requisition_items").select("cost_per_unit, quantity").in_("requisition_id", ids).execute()
        items_rows = rows(items)
        total = sum(item['cost_per_unit'] * item['quantity'] for item in items_rows) if items_rows else 0
        return {"date": date.isoformat(), "total": total}
    except Exception as e:
        raise server_error(e, "Loading daily total")

# ============= STATISTICS =============
@router.get("/stats/summary")
async def get_stats(current_user: dict = Depends(get_current_user)):
    try:
        reqs_q = apply_list_scope(supabase.table("requisitions").select("id, status, section"), current_user, "requisitions")
        reqs = reqs_q.execute()
        items = supabase.table("requisition_items").select("requisition_id, cost_per_unit, quantity").execute()
        items_rows = rows(items)
        req_rows = rows(reqs)
        if viewer_scope(current_user) is not None:
            visible_ids = {r["id"] for r in req_rows}
            items_rows = [it for it in items_rows if it.get("requisition_id") in visible_ids]
        total_cost = sum(item['cost_per_unit'] * item['quantity'] for item in items_rows) if items_rows else 0
        status_counts = count_by(req_rows, 'status')
        section_counts = count_by(req_rows, 'section')
        return {
            "total_requisitions": len(req_rows),
            "total_cost": round(total_cost, 2),
            "status_breakdown": status_counts,
            "section_breakdown": section_counts
        }
    except Exception as e:
        raise server_error(e, "Loading stats")
