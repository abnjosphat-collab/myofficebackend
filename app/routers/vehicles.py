"""
Vehicles Router — fleet register, readings, services and the service dashboard.

The register itself is a plain CrudRouter fit (like drivers). Everything else —
readings, service history, per-type service plans, and the computed dashboard —
is appended below on the same router, contractors-style. Countdown math lives in
app/vehicle_status.py (pure, unit-tested).

Run supabase_migration_vehicles.sql in Supabase before using this router.
"""
from datetime import datetime
from typing import Optional, cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.clock import today_harare
from app.crud_router import CrudRouter
from app.db_helpers import get_or_404
from app.errors import server_error
from app.supabase_client import supabase
from app.auth import get_current_user
from app.vehicle_status import compute_status, status_sort_key

VEHICLE_TYPES = ["Open truck", "Light vehicle", "Bus", "Minibus", "Ore truck"]
VEHICLE_STATUSES = ["active", "workshop", "retired"]


class VehicleCreate(BaseModel):
    fleet_number: str = Field(..., min_length=1)
    plate: Optional[str] = None
    make_model: Optional[str] = None
    vehicle_type: str = Field(..., min_length=1)
    department: Optional[str] = None
    driver_id: Optional[int] = None
    status: str = Field("active")
    licence_expiry: Optional[str] = None
    roadworthy_expiry: Optional[str] = None
    notes: Optional[str] = None


class VehicleUpdate(BaseModel):
    fleet_number: Optional[str] = Field(None, min_length=1)
    plate: Optional[str] = None
    make_model: Optional[str] = None
    vehicle_type: Optional[str] = None
    department: Optional[str] = None
    driver_id: Optional[int] = None
    status: Optional[str] = None
    licence_expiry: Optional[str] = None
    roadworthy_expiry: Optional[str] = None
    notes: Optional[str] = None


class ReadingCreate(BaseModel):
    reading_date: str = Field(..., min_length=1)
    odometer_km: Optional[float] = None
    engine_hours: Optional[float] = None
    recorded_by: Optional[str] = None
    notes: Optional[str] = None


class ServiceCreate(BaseModel):
    service_date: str = Field(..., min_length=1)
    odometer_km: Optional[float] = None
    engine_hours: Optional[float] = None
    description: Optional[str] = None


class ServicePlanUpsert(BaseModel):
    service_km_interval: Optional[float] = None
    service_hours_interval: Optional[float] = None
    service_months_interval: Optional[int] = None


def _clean_vehicle_write(data: dict) -> dict:
    for field in ("fleet_number", "plate", "make_model", "vehicle_type", "department", "licence_expiry", "roadworthy_expiry", "notes"):
        if isinstance(data.get(field), str) and field in ("fleet_number", "vehicle_type"):
            data[field] = data[field].strip()
        elif data.get(field) == "":
            data[field] = None
    return data


def _before_create(data: dict) -> dict:
    data = _clean_vehicle_write(data)
    now = datetime.utcnow().isoformat()
    data["created_at"] = now
    data["updated_at"] = now
    return data


def _before_update(data: dict) -> dict:
    data = _clean_vehicle_write(data)
    data["updated_at"] = datetime.utcnow().isoformat()
    return data


router: APIRouter = CrudRouter(
    "vehicles", VehicleCreate, VehicleUpdate,
    order_by="fleet_number",
    filters={"vehicle_type": "vehicle_type", "status": "status", "department": "department"},
    search_columns=["fleet_number", "plate", "make_model", "department"],
    default_limit=1000,
    not_found="Vehicle not found",
    before_create=_before_create,
    before_update=_before_update,
).router


# ─── Dashboard: countdowns computed server-side, worst first ─────────────────

@router.get("/dashboard", dependencies=[Depends(get_current_user)])
async def vehicle_dashboard():
    try:
        vehicles = cast(list[dict], supabase.table("vehicles").select("*").order("fleet_number").execute().data or [])
        readings = cast(list[dict], (
            supabase.table("vehicle_readings").select("*")
            .order("reading_date", desc=True).order("id", desc=True).execute().data or []
        ))
        services = cast(list[dict], (
            supabase.table("vehicle_services").select("*")
            .order("service_date", desc=True).order("id", desc=True).execute().data or []
        ))
        plans = cast(list[dict], supabase.table("vehicle_service_plans").select("*").execute().data or [])
    except Exception as e:
        raise server_error(e, "Loading the fleet dashboard")

    plans_by_type = {p["vehicle_type"]: p for p in plans}
    latest_reading: dict = {}
    for r in readings:
        latest_reading.setdefault(r["vehicle_id"], r)
    latest_service: dict = {}
    for s in services:
        latest_service.setdefault(s["vehicle_id"], s)

    today = today_harare()
    rows = []
    for v in vehicles:
        status = compute_status(
            v,
            latest_reading.get(v["id"]),
            latest_service.get(v["id"]),
            plans_by_type.get(v.get("vehicle_type") or ""),
            today,
        )
        rows.append({**v, "service": status})
    rows.sort(key=lambda r: status_sort_key(r["service"]))
    return rows


# ─── Readings ─────────────────────────────────────────────────────────────────

@router.get("/{vehicle_id}/readings", dependencies=[Depends(get_current_user)])
async def list_readings(vehicle_id: int):
    get_or_404(supabase, "vehicles", vehicle_id, detail="Vehicle not found")
    r = (
        supabase.table("vehicle_readings").select("*").eq("vehicle_id", vehicle_id)
        .order("reading_date", desc=True).order("id", desc=True).execute()
    )
    return r.data or []


@router.post("/{vehicle_id}/readings")
async def create_reading(vehicle_id: int, data: ReadingCreate, current_user: dict = Depends(get_current_user)):
    get_or_404(supabase, "vehicles", vehicle_id, detail="Vehicle not found")
    if data.odometer_km is None and data.engine_hours is None:
        raise HTTPException(422, "Record an odometer reading, engine hours, or both.")
    try:
        payload = {**data.model_dump(exclude_none=True), "vehicle_id": vehicle_id}
        r = supabase.table("vehicle_readings").insert(payload).execute()
        if not r.data:
            raise HTTPException(500, "Insert failed")
        return r.data[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Recording the reading")


# ─── Service history ──────────────────────────────────────────────────────────

@router.get("/{vehicle_id}/services", dependencies=[Depends(get_current_user)])
async def list_services(vehicle_id: int):
    get_or_404(supabase, "vehicles", vehicle_id, detail="Vehicle not found")
    r = (
        supabase.table("vehicle_services").select("*").eq("vehicle_id", vehicle_id)
        .order("service_date", desc=True).order("id", desc=True).execute()
    )
    return r.data or []


@router.post("/{vehicle_id}/services")
async def create_service(vehicle_id: int, data: ServiceCreate, current_user: dict = Depends(get_current_user)):
    get_or_404(supabase, "vehicles", vehicle_id, detail="Vehicle not found")
    try:
        payload = {**data.model_dump(exclude_none=True), "vehicle_id": vehicle_id}
        r = supabase.table("vehicle_services").insert(payload).execute()
        if not r.data:
            raise HTTPException(500, "Insert failed")
        return r.data[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Recording the service")


# ─── Service plans (per vehicle type) ─────────────────────────────────────────

@router.get("/service-plans", dependencies=[Depends(get_current_user)])
async def list_service_plans():
    r = supabase.table("vehicle_service_plans").select("*").order("vehicle_type").execute()
    return r.data or []


@router.put("/service-plans/{vehicle_type}")
async def upsert_service_plan(vehicle_type: str, data: ServicePlanUpsert, current_user: dict = Depends(get_current_user)):
    payload = data.model_dump(exclude_unset=True)
    now = datetime.utcnow().isoformat()
    try:
        existing = cast(list[dict], (
            supabase.table("vehicle_service_plans").select("id")
            .eq("vehicle_type", vehicle_type).execute().data or []
        ))
        if existing:
            r = supabase.table("vehicle_service_plans").update({**payload, "updated_at": now}).eq("id", existing[0]["id"]).execute()
        else:
            r = supabase.table("vehicle_service_plans").insert(
                {"vehicle_type": vehicle_type, **payload, "created_at": now, "updated_at": now}
            ).execute()
        if not r.data:
            raise HTTPException(500, "Save failed")
        return r.data[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Saving the service plan")
