"""
Checklists Router — machine inspection templates and filled records (Experimental B2).

Templates are seeded from the paper workbooks (scripts/parse_checklists.py ->
supabase_seed_checklist_templates.sql). Records are filled on phones/desktops:
header + one outcome per item (ok / defect / na), draft or submitted. Defects are
listed flat for supervisors. All list endpoints are server-filtered and paged.
"""
from datetime import datetime
from typing import Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.db_helpers import get_or_404
from app.errors import server_error
from app.supabase_client import supabase

router = APIRouter()

OUTCOMES = ("ok", "defect", "na")
STATUSES = ("draft", "submitted")


class ResultIn(BaseModel):
    item_id: int
    outcome: str
    note: Optional[str] = None


class RecordCreate(BaseModel):
    template_id: int
    equipment_id: Optional[int] = None
    vehicle_id: Optional[int] = None
    checklist_date: str = Field(..., min_length=1)
    performed_by: Optional[str] = None
    job_card_ref: Optional[str] = None
    time_from: Optional[str] = None
    time_to: Optional[str] = None
    status: str = Field("draft")
    results: list[ResultIn] = Field(default_factory=list)


class RecordUpdate(BaseModel):
    performed_by: Optional[str] = None
    job_card_ref: Optional[str] = None
    time_from: Optional[str] = None
    time_to: Optional[str] = None
    status: Optional[str] = None
    results: Optional[list[ResultIn]] = None


def _valid_results(template_id: int, results: list[ResultIn]) -> list[dict]:
    """Outcomes must be known words and items must belong to this template."""
    for r in results:
        if r.outcome not in OUTCOMES:
            raise HTTPException(422, f"Outcome '{r.outcome}' is not one of ok, defect, na.")
    if not results:
        return []
    sections = cast(list[dict], supabase.table("checklist_sections").select("id").eq("template_id", template_id).execute().data or [])
    section_ids = [s["id"] for s in sections]
    if not section_ids:
        raise HTTPException(422, "This checklist has no items.")
    items = cast(list[dict], supabase.table("checklist_items").select("id").in_("section_id", section_ids).execute().data or [])
    allowed = {i["id"] for i in items}
    bad = [r.item_id for r in results if r.item_id not in allowed]
    if bad:
        raise HTTPException(422, f"Items {bad[:3]} do not belong to this checklist.")
    return [r.model_dump() for r in results]


def _shape_record(record: dict, results: list[dict]) -> dict:
    defects = sum(1 for r in results if r.get("outcome") == "defect")
    return {**record, "results": results, "defect_count": defects, "answered_count": len(results)}


@router.get("/templates", dependencies=[Depends(get_current_user)])
async def list_templates(machine_type: Optional[str] = None, trade: Optional[str] = None, frequency: Optional[str] = None):
    q = supabase.table("checklist_templates").select("*").eq("is_active", True)
    if machine_type:
        q = q.eq("machine_type", machine_type)
    if trade:
        q = q.eq("trade", trade)
    if frequency:
        q = q.eq("frequency", frequency)
    r = q.order("machine_type").order("frequency").order("trade").execute()
    return r.data or []


@router.get("/templates/{template_id}", dependencies=[Depends(get_current_user)])
async def get_template(template_id: int):
    template = get_or_404(supabase, "checklist_templates", template_id, detail="Checklist not found")
    sections = cast(list[dict], supabase.table("checklist_sections").select("*").eq("template_id", template_id).order("id").execute().data or [])
    items = cast(list[dict], supabase.table("checklist_items").select("*").order("id").execute().data or [])
    by_section: dict[int, list[dict]] = {}
    for it in items:
        by_section.setdefault(it["section_id"], []).append(it)
    return {
        **template,
        "sections": [{**s, "items": by_section.get(s["id"], [])} for s in sections],
    }


@router.get("/machines", dependencies=[Depends(get_current_user)])
async def list_machines():
    templates = cast(list[dict], supabase.table("checklist_templates").select("machine_type").eq("is_active", True).execute().data or [])
    counts: dict[str, int] = {}
    for t in templates:
        counts[t["machine_type"]] = counts.get(t["machine_type"], 0) + 1
    return [{"machine_type": m, "checklists": counts[m]} for m in sorted(counts)]


@router.post("/records")
async def create_record(data: RecordCreate, current_user: dict = Depends(get_current_user)):
    get_or_404(supabase, "checklist_templates", data.template_id, detail="Checklist not found")
    if data.status not in STATUSES:
        raise HTTPException(422, "Status must be draft or submitted.")
    if data.vehicle_id:
        get_or_404(supabase, "vehicles", data.vehicle_id, detail="Vehicle not found")
    results = _valid_results(data.template_id, data.results)
    try:
        now = datetime.utcnow().isoformat()
        payload = {**data.model_dump(exclude={"results"}, exclude_none=True), "created_at": now, "updated_at": now}
        r = supabase.table("checklist_records").insert(payload).execute()
        if not r.data:
            raise HTTPException(500, "Insert failed")
        record = cast(dict, r.data[0])
        if results:
            rows = [{**res, "record_id": record["id"]} for res in results]
            supabase.table("checklist_results").insert(rows).execute()
        return _shape_record(record, results)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Saving the checklist")


@router.patch("/records/{record_id}")
async def update_record(record_id: int, data: RecordUpdate, current_user: dict = Depends(get_current_user)):
    record = get_or_404(supabase, "checklist_records", record_id, detail="Checklist record not found")
    if data.status is not None and data.status not in STATUSES:
        raise HTTPException(422, "Status must be draft or submitted.")
    if data.results is not None:
        _valid_results(record["template_id"], data.results)
    try:
        payload = {**data.model_dump(exclude={"results"}, exclude_unset=True), "updated_at": datetime.utcnow().isoformat()}
        if payload:
            supabase.table("checklist_records").update(payload).eq("id", record_id).execute()
        if data.results is not None:
            existing = cast(list[dict], supabase.table("checklist_results").select("*").eq("record_id", record_id).execute().data or [])
            by_item = {r["item_id"]: r for r in existing}
            for res in data.results:
                body = res.model_dump()
                if res.item_id in by_item:
                    supabase.table("checklist_results").update(body).eq("id", by_item[res.item_id]["id"]).execute()
                else:
                    supabase.table("checklist_results").insert({**body, "record_id": record_id}).execute()
        fresh = get_or_404(supabase, "checklist_records", record_id, detail="Checklist record not found")
        results = cast(list[dict], supabase.table("checklist_results").select("*").eq("record_id", record_id).execute().data or [])
        return _shape_record(fresh, results)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating the checklist")


@router.get("/records", dependencies=[Depends(get_current_user)])
async def list_records(
    template_id: Optional[int] = None,
    equipment_id: Optional[int] = None,
    vehicle_id: Optional[int] = None,
    machine_type: Optional[str] = None,
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    if machine_type:
        templates = cast(list[dict], supabase.table("checklist_templates").select("id").eq("machine_type", machine_type).execute().data or [])
        template_ids = [t["id"] for t in templates]
        if not template_ids:
            return []
    q = supabase.table("checklist_records").select("*")
    if template_id:
        q = q.eq("template_id", template_id)
    elif machine_type:
        q = q.in_("template_id", template_ids)
    if equipment_id:
        q = q.eq("equipment_id", equipment_id)
    if vehicle_id:
        q = q.eq("vehicle_id", vehicle_id)
    if status:
        q = q.eq("status", status)
    if date_from:
        q = q.gte("checklist_date", date_from)
    if date_to:
        q = q.lte("checklist_date", date_to)
    rows = cast(list[dict], q.order("checklist_date", desc=True).order("id", desc=True).limit(limit).offset(offset).execute().data or [])
    if not rows:
        return []
    results = cast(list[dict], supabase.table("checklist_results").select("record_id, outcome").in_("record_id", [r["id"] for r in rows]).execute().data or [])
    by_record: dict[int, list[dict]] = {}
    for res in results:
        by_record.setdefault(res["record_id"], []).append(res)
    templates_now = cast(list[dict], supabase.table("checklist_templates").select("id, machine_type, title").in_("id", list({r["template_id"] for r in rows})).execute().data or [])
    tmap = {t["id"]: t for t in templates_now}
    return [
        {**r, "defect_count": sum(1 for x in by_record.get(r["id"], []) if x.get("outcome") == "defect"),
         "answered_count": len(by_record.get(r["id"], [])),
         "machine_type": tmap.get(r["template_id"], {}).get("machine_type"),
         "template_title": tmap.get(r["template_id"], {}).get("title")}
        for r in rows
    ]


@router.get("/records/{record_id}", dependencies=[Depends(get_current_user)])
async def get_record(record_id: int):
    record = get_or_404(supabase, "checklist_records", record_id, detail="Checklist record not found")
    results = cast(list[dict], supabase.table("checklist_results").select("*").eq("record_id", record_id).execute().data or [])
    return _shape_record(record, results)


@router.get("/defects", dependencies=[Depends(get_current_user)])
async def list_defects(
    machine_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    q = supabase.table("checklist_results").select("*, checklist_records!inner(checklist_date, performed_by, status, template_id), checklist_items(component, task)")
    q = q.eq("outcome", "defect").eq("checklist_records.status", "submitted")
    if date_from:
        q = q.gte("checklist_records.checklist_date", date_from)
    if date_to:
        q = q.lte("checklist_records.checklist_date", date_to)
    rows = cast(list[dict], q.order("id", desc=True).limit(limit).offset(offset).execute().data or [])
    if machine_type and rows:
        template_ids = list({(r.get("checklist_records") or {}).get("template_id") for r in rows} - {None})
        templates = cast(list[dict], supabase.table("checklist_templates").select("id, machine_type, title").in_("id", template_ids).execute().data or [])
        tmap = {t["id"]: t for t in templates}
        rows = [r for r in rows if tmap.get((r.get("checklist_records") or {}).get("template_id"), {}).get("machine_type") == machine_type]
        for r in rows:
            t = tmap.get((r.get("checklist_records") or {}).get("template_id"), {})
            r["machine_type"] = t.get("machine_type")
            r["template_title"] = t.get("title")
    return rows
