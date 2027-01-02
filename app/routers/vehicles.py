"""
Vehicles Router — fleet register, readings, services and the service dashboard.

The register itself is a plain CrudRouter fit (like drivers). Everything else —
readings, service history, per-type service plans, and the computed dashboard —
is appended below on the same router, contractors-style. Countdown math lives in
app/vehicle_status.py (pure, unit-tested).

Run supabase_migration_vehicles.sql in Supabase before using this router.
"""
import calendar
import math
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.clock import today_harare
from app.crud_router import CrudRouter
from app.db_helpers import get_or_404
from app.errors import server_error
from app.supabase_client import supabase
from app.auth import get_current_user
from app.audit import actor_name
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


class DayVehicleReading(BaseModel):
    """One vehicle's meters for the Month batch save.

    A meter left as None was not entered and is never written. `expected_km` /
    `expected_hours` are the checkpoint values the operator saw (sent only when
    editing a day that already has a checkpoint); a mismatch is a conflict.
    """

    vehicle_id: int
    odometer_km: Optional[float] = None
    engine_hours: Optional[float] = None
    expected_km: Optional[float] = None
    expected_hours: Optional[float] = None


class DayBatchRequest(BaseModel):
    """One date's readings for the fleet, saved together with per-row outcomes."""

    date: str
    readings: List[DayVehicleReading]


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
    for r in readings:  # newest first: first non-null value per meter wins
        entry = latest_reading.setdefault(r["vehicle_id"], {"odometer_km": None, "engine_hours": None})
        if entry["odometer_km"] is None:
            entry["odometer_km"] = r.get("odometer_km")
        if entry["engine_hours"] is None:
            entry["engine_hours"] = r.get("engine_hours")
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


# ─── Month view: one bounded fleet read + one bounded fleet-day save ──────────

def _latest_per_meter(rows_desc: List[dict]) -> Dict[str, Optional[float]]:
    """Latest value per meter from rows ordered newest first (partial readings keep
    the other meter's own latest value and date instead of hiding it)."""
    latest: Dict[str, Optional[float]] = {"odometer_km": None, "engine_hours": None}
    for row in rows_desc:
        for meter in latest:
            if latest[meter] is None and row.get(meter) is not None:
                latest[meter] = row.get(meter)
        if all(v is not None for v in latest.values()):
            break
    return latest


def _neighbour_meter(supabase_client, vehicle_id: int, meter: str, date_str: str, *, before: bool) -> Optional[Dict[str, Any]]:
    """Nearest reading strictly before (or after) `date_str` holding `meter`, scanning
    a bounded window of the closest rows so a partial reading never hides it."""
    query = supabase_client.table("vehicle_readings").select("reading_date,odometer_km,engine_hours")\
        .eq("vehicle_id", vehicle_id)
    query = query.lt("reading_date", date_str) if before else query.gt("reading_date", date_str)
    rows = query.order("reading_date", desc=before).order("id", desc=before).limit(50).execute().data or []
    for row in rows:
        if row.get(meter) is not None:
            return {"date": row.get("reading_date"), "value": row.get(meter)}
    return None


def _meter_problem(label: str, value: Optional[float], previous: Optional[Dict[str, Any]],
                   following: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why one entered meter cannot be saved, or None. Each meter is judged alone:
    entering kilometres never needs, changes or erases engine hours."""
    if value is None:
        return None
    if not math.isfinite(value):
        return f"{label} must be a number."
    if value < 0:
        return f"{label} cannot be negative."
    if previous is not None and value < previous["value"]:
        return (f"{label} below the previous reading on {previous['date']} ({previous['value']}). "
                "A lower meter needs review — check for a meter reset or replacement and record the evidence.")
    if following is not None and value > following["value"]:
        return f"{label} above the next saved reading on {following['date']} — correct one of them."
    return None


@router.get("/readings/month", dependencies=[Depends(get_current_user)])
async def get_vehicle_readings_for_month(month: str):
    """One bounded fleet read for the Vehicles Month grid.

    Args:
        month: Calendar month as YYYY-MM (Harare dates, as stored).

    Returns:
        Every vehicle (fleet-number order, retired included so their readings stay
        discoverable) with its in-month reading rows, the latest known value per
        meter before the month, its service plan and the server-computed countdown
        from the latest known value of each meter.
    """
    try:
        from datetime import date as _date
        start = _date.fromisoformat(f"{month}-01")
        month_end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid month. Use YYYY-MM.")
    try:
        vehicles = cast(list[dict], supabase.table("vehicles")
                        .select("id,fleet_number,plate,make_model,vehicle_type,status,licence_expiry,roadworthy_expiry,created_at")
                        .order("fleet_number").execute().data or [])
        month_rows = cast(list[dict], supabase.table("vehicle_readings")
                          .select("id,vehicle_id,reading_date,odometer_km,engine_hours,recorded_by")
                          .gte("reading_date", start.isoformat()).lte("reading_date", month_end.isoformat())
                          .order("reading_date").order("id").execute().data or [])
        service_rows = cast(list[dict], supabase.table("vehicle_services")
                            .select("vehicle_id,service_date,odometer_km,engine_hours")
                            .order("service_date", desc=True).order("id", desc=True).execute().data or [])
        plans = cast(list[dict], supabase.table("vehicle_service_plans").select("*").execute().data or [])
    except Exception as e:
        raise server_error(e, "Loading the fleet month")
    plans_by_type = {p["vehicle_type"]: p for p in plans}
    by_vehicle: Dict[Any, List[dict]] = defaultdict(list)
    for row in month_rows:
        by_vehicle[row["vehicle_id"]].append(row)
    latest_service: Dict[Any, dict] = {}
    for row in service_rows:
        latest_service.setdefault(row["vehicle_id"], row)
    today = today_harare()
    units = []
    for vehicle in vehicles:
        vid = vehicle["id"]
        rows = by_vehicle.get(vid, [])
        predecessor_km = _neighbour_meter(supabase, vid, "odometer_km", start.isoformat(), before=True)
        predecessor_hours = _neighbour_meter(supabase, vid, "engine_hours", start.isoformat(), before=True)
        synthetic = dict(_latest_per_meter(list(reversed(rows))))
        if synthetic["odometer_km"] is None and predecessor_km is not None:
            synthetic["odometer_km"] = predecessor_km["value"]
        if synthetic["engine_hours"] is None and predecessor_hours is not None:
            synthetic["engine_hours"] = predecessor_hours["value"]
        plan = plans_by_type.get(vehicle.get("vehicle_type") or "")
        units.append({
            "vehicle": vehicle,
            "readings": rows,
            "predecessor_km": predecessor_km,
            "predecessor_hours": predecessor_hours,
            "plan": plan,
            "service": compute_status(vehicle, synthetic, latest_service.get(vid), plan, today),
        })
    return {"month": month, "days_in_month": month_end.day, "units": units}


@router.post("/readings/day/batch")
async def save_vehicle_day_readings(request: DayBatchRequest, current_user: dict = Depends(get_current_user)):
    """Save one date's meters for the fleet, row by row, meter by meter.

    The day's canonical checkpoint is the vehicle's highest-id reading row that day
    (the row the dashboard already reads). When several rows that day disagree on a
    meter being saved, the row is needs_correction and nothing is written — history
    is preserved, never merged or silently chosen. A meter not entered is not
    written; a new day inserts one row; outcomes distinguish saved, needs_correction,
    conflict and unconfirmed (error) so a lost response reconciles before any retry.
    """
    try:
        from datetime import date as _date
        day = _date.fromisoformat(request.date)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    if day > today_harare():
        raise HTTPException(status_code=400, detail="Reading date cannot be in the future.")
    if len(request.readings) > 250:
        raise HTTPException(status_code=400, detail="Too many readings in one save.")
    outcomes: List[Dict[str, Any]] = []
    for row in request.readings:
        outcome: Dict[str, Any] = {"vehicle_id": row.vehicle_id}
        try:
            vehicle_rows = supabase.table("vehicles").select("id,status").eq("id", row.vehicle_id).execute()
            if not vehicle_rows.data:
                outcomes.append({**outcome, "status": "needs_correction", "message": "That vehicle is no longer in the register."})
                continue
            if row.odometer_km is None and row.engine_hours is None:
                outcomes.append({**outcome, "status": "needs_correction", "message": "Enter kilometres, engine hours, or both."})
                continue
            day_rows = cast(list[dict], supabase.table("vehicle_readings")
                            .select("id,odometer_km,engine_hours").eq("vehicle_id", row.vehicle_id)
                            .eq("reading_date", request.date).order("id").execute().data or [])
            checkpoint = day_rows[-1] if day_rows else None
            problem = None
            for meter, label in (("odometer_km", "Odometer"), ("engine_hours", "Engine hours")):
                value = row.odometer_km if meter == "odometer_km" else row.engine_hours
                if value is None:
                    continue
                distinct = {r.get(meter) for r in day_rows if r.get(meter) is not None}
                if len(distinct) > 1:
                    problem = (f"Several different {label.lower()} readings exist for this day. "
                               "Review the vehicle's reading history before saving.")
                    break
                problem = _meter_problem(
                    label, value,
                    _neighbour_meter(supabase, row.vehicle_id, meter, request.date, before=True),
                    _neighbour_meter(supabase, row.vehicle_id, meter, request.date, before=False),
                )
                if problem:
                    break
            if problem:
                outcomes.append({**outcome, "status": "needs_correction", "message": problem})
                continue
            expected_given = "expected_km" in row.model_fields_set or "expected_hours" in row.model_fields_set
            if expected_given:
                seen = (row.expected_km, row.expected_hours)
                current = (checkpoint.get("odometer_km") if checkpoint else None,
                           checkpoint.get("engine_hours") if checkpoint else None)
                def _same(a, b):
                    return (a is None and b is None) or (a is not None and b is not None and abs(a - b) < 1e-9)
                if not (_same(seen[0], current[0]) and _same(seen[1], current[1])):
                    outcomes.append({**outcome, "status": "conflict", "message": (
                        "This day's reading changed since you opened it. Reload the day before saving over it.")})
                    continue
            fields = {k: v for k, v in (("odometer_km", row.odometer_km), ("engine_hours", row.engine_hours)) if v is not None}
            if checkpoint:
                supabase.table("vehicle_readings").update(fields).eq("id", checkpoint["id"]).execute()
                saved_id = checkpoint["id"]
                saved_km = row.odometer_km if row.odometer_km is not None else checkpoint.get("odometer_km")
                saved_hours = row.engine_hours if row.engine_hours is not None else checkpoint.get("engine_hours")
            else:
                inserted = supabase.table("vehicle_readings").insert(
                    {"vehicle_id": row.vehicle_id, "reading_date": request.date,
                     "recorded_by": actor_name(), **fields}).execute()
                inserted_rows = cast(list[dict], inserted.data or [])
                if not inserted_rows:
                    raise RuntimeError("Insert returned no row")
                saved_id = inserted_rows[0].get("id")
                saved_km, saved_hours = row.odometer_km, row.engine_hours
            outcomes.append({**outcome, "status": "saved", "id": saved_id,
                             "odometer_km": saved_km, "engine_hours": saved_hours})
        except Exception as row_error:
            outcomes.append({**outcome, "status": "error", "message": (
                f"This save was not confirmed ({row_error}). Reload the day to check what was saved.")})
    return {"success": True, "date": request.date, "outcomes": outcomes}
