# app/routers/completion_works.py — the completion-of-works register.
# Signed completion paper is issued, circulates for signature and must be
# findable afterwards; today it is paper only. This register tracks the
# circulation (prepared -> with signatory -> signed copy filed). The issued
# version is preserved: a revision is a new linked row, never an overwrite.
# Files themselves live in Documents; the register carries the signed copy's
# Documents reference (file name) so a returned scan is matched by the
# register reference printed on the issued copy.
import re
from datetime import datetime, date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import get_current_user, require_role
from app.db_helpers import get_or_404
from app.errors import server_error
from app.supabase_client import supabase, rows, one_row

router = APIRouter()

STATUSES = ("prepared", "with_signatory", "signed_filed")


class CompletionWorkCreate(BaseModel):
    title: str
    work_ref: str = ""
    notes: str = ""
    revision_of: Optional[int] = None


class CompletionWorkUpdate(BaseModel):
    title: Optional[str] = None
    work_ref: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None
    signatory_name: Optional[str] = None
    signed_copy_ref: Optional[str] = None
    expected_updated_at: Optional[str] = None


def _valid_status(value: str) -> str:
    if value not in STATUSES:
        raise HTTPException(status_code=422, detail="Status must be prepared, with signatory or signed copy filed.")
    return value


def _last_seq(year: int) -> int:
    resp = supabase.table("completion_works").select("reference").like("reference", f"COW-{year}-%").order("reference", desc=True).limit(1).execute()
    found = one_row(resp)
    if not found:
        return 0
    m = re.search(r"-(\d+)$", found.get("reference") or "")
    return int(m.group(1)) if m else 0


@router.get("/")
async def list_completion_works(status: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    try:
        q = supabase.table("completion_works").select("*")
        if status:
            q = q.eq("status", _valid_status(status))
        return rows(q.order("created_at", desc=True).limit(200).execute())
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading completion of works")


@router.post("/")
async def create_completion_work(body: CompletionWorkCreate, current_user: dict = Depends(get_current_user)):
    try:
        title = (body.title or "").strip()
        if not title:
            raise HTTPException(status_code=422, detail="Enter what this completion of works covers.")
        year = date.today().year
        now = datetime.utcnow().isoformat()
        data = {
            "reference": f"COW-{year}-{_last_seq(year) + 1:04d}",
            "title": title,
            "work_ref": (body.work_ref or "").strip(),
            "notes": (body.notes or "").strip(),
            "status": "prepared",
            "signatory_name": "",
            "signed_copy_ref": "",
            "revision_of": body.revision_of,
            "created_by": current_user.get("name") or current_user.get("email") or "",
            "created_at": now,
            "updated_at": now,
        }
        created = one_row(supabase.table("completion_works").insert(data).execute())
        if created is None:
            raise HTTPException(status_code=500, detail="Failed to add the completion of works entry")
        return created
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Adding completion of works entry")


@router.patch("/{work_id}")
async def update_completion_work(work_id: int, update: CompletionWorkUpdate, current_user: dict = Depends(get_current_user)):
    try:
        existing = get_or_404(supabase, "completion_works", work_id, detail="Completion of works entry not found")
        update_data = update.model_dump(exclude_unset=True)
        expected = update_data.pop("expected_updated_at", None)
        if expected is not None and existing.get("updated_at") != expected:
            raise HTTPException(status_code=409, detail="This entry changed since you opened it. Reopen it and try again.")
        if existing.get("status") == "signed_filed" and update_data:
            raise HTTPException(status_code=409, detail="A filed signed copy is preserved as issued. Add a revision instead of editing it.")
        if "status" in update_data:
            update_data["status"] = _valid_status(update_data["status"])
            if update_data["status"] == "with_signatory" and not (update_data.get("signatory_name") or existing.get("signatory_name") or "").strip():
                raise HTTPException(status_code=422, detail="Name the signatory it has gone to.")
            if update_data["status"] == "signed_filed" and not (update_data.get("signed_copy_ref") or existing.get("signed_copy_ref") or "").strip():
                raise HTTPException(status_code=422, detail="File the signed copy in Documents first, then record its reference.")
        if "title" in update_data:
            update_data["title"] = str(update_data["title"]).strip()
            if not update_data["title"]:
                raise HTTPException(status_code=422, detail="Enter what this completion of works covers.")
        update_data["updated_at"] = datetime.utcnow().isoformat()
        supabase.table("completion_works").update(update_data).eq("id", work_id).execute()
        return one_row(supabase.table("completion_works").select("*").eq("id", work_id).execute())
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating completion of works entry")


@router.delete("/{work_id}")
async def delete_completion_work(work_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        get_or_404(supabase, "completion_works", work_id, detail="Completion of works entry not found")
        supabase.table("completion_works").delete().eq("id", work_id).execute()
        return {"success": True, "message": "Completion of works entry deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting completion of works entry")
