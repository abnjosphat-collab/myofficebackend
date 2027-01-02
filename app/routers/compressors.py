# app/routers/compressors.py
# Complete Compressor Tracking System Backend API with Supabase Integration

import calendar
import math
import os
import json
import uuid
import logging
from datetime import date, datetime, timedelta
from typing import List, Dict, Optional, Any, Tuple
from enum import Enum
from collections import defaultdict

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Depends, Query, Body, BackgroundTasks, Form, UploadFile, File, Request
from app.clock import today_harare
from app.uploads import read_and_validate_upload
from app.rate_limit import limiter
from app.aggregation import count_by
from app.db_helpers import apply_date_range
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
import asyncio
from contextlib import asynccontextmanager
import numpy as np
import pandas as pd
import io
import csv

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)

# Database table names - MAKE SURE THESE MATCH YOUR SUPABASE TABLES
COMPRESSORS_TABLE = "compressors"
READINGS_TABLE = "compressor_readings"
DAILY_ENTRIES_TABLE = "daily_entries"
SERVICE_RECORDS_TABLE = "service_records"
MAINTENANCE_SCHEDULE_TABLE = "maintenance_schedule"
ALERTS_TABLE = "alerts"
SERVICE_INTERVALS_TABLE = "service_intervals"
SCHEDULES_TABLE = "maintenance_schedules"
#: Marker in a routine schedule's equipment_info, holding the register item id (stable across renames).
ROUTINE_MARKER_PREFIX = "compressor-routine:"

# Hour-service milestones in running hours (owner, 13 Oct 2026 — replaces the 1000–16000 ladder). Same ladder
# for every compressor; the frontend's SERVICE_INTERVALS and the service_intervals table rows must match.
SERVICE_MILESTONES = [400, 800, 1000, 2000, 4000, 8000]

# Create router
router = APIRouter()

# Enums
class CompressorStatus(str, Enum):
    RUNNING = "running"
    STANDBY = "standby"
    MAINTENANCE = "maintenance"
    OFFLINE = "offline"

class ServiceUrgency(str, Enum):
    CRITICAL = "critical"    # Due now or overdue
    HIGH = "high"            # Due in 0-7 days
    MEDIUM = "medium"        # Due in 8-30 days
    LOW = "low"             # Due in 31+ days
    COMPLETED = "completed"  # Service completed

class AlertType(str, Enum):
    MAINTENANCE_DUE = "maintenance_due"
    EFFICIENCY_LOW = "efficiency_low"
    PRESSURE_HIGH = "pressure_high"
    TEMPERATURE_HIGH = "temperature_high"
    HOURS_EXCEEDED = "hours_exceeded"
    SYSTEM = "system"

# Pydantic Models
class CompressorCreate(BaseModel):
    """Start tracking a compressor that is in the Equipment register. Its name, model and location come from there."""
    equipment_id: Optional[int] = None
    status: CompressorStatus = CompressorStatus.STANDBY
    color: str = "bg-blue-500"
    initial_total_running: float = 0.0  # Starting point for calculations
    initial_total_loaded: float = 0.0   # Starting point for calculations
    manufacturer: Optional[str] = None
    installation_date: Optional[str] = None
    last_service_date: Optional[str] = None
    notes: Optional[str] = None

class CompressorUpdate(BaseModel):
    name: Optional[str] = None
    model: Optional[str] = None
    capacity: Optional[str] = None
    status: Optional[CompressorStatus] = None
    location: Optional[str] = None
    color: Optional[str] = None
    initial_total_running: Optional[float] = None
    initial_total_loaded: Optional[float] = None
    total_running_hours: Optional[float] = None
    total_loaded_hours: Optional[float] = None
    last_service_date: Optional[str] = None
    notes: Optional[str] = None

class DailyUpdateRequest(BaseModel):
    compressor_id: str
    date: str
    current_total_running: float
    current_total_loaded: float
    # Optional measurements: omitted (None) preserves what is already stored on an
    # existing reading instead of overwriting it with a 0.0 default.
    pressure: Optional[float] = None
    temperature: Optional[float] = None
    notes: Optional[str] = None


class DayReadingWrite(BaseModel):
    """One compressor's cumulative meters for the batch day save.

    `expected_updated_at` is the saved row's stamp the operator saw; a mismatch
    means someone else changed that reading meanwhile.
    """

    compressor_id: str
    running: float
    loaded: float
    expected_updated_at: Optional[str] = None


class DayBatchRequest(BaseModel):
    """One date's readings for the fleet, saved together with per-row outcomes."""

    date: str
    readings: List[DayReadingWrite]

class ServiceRecordCreate(BaseModel):
    compressor_id: str
    service_type: str
    service_date: str
    running_hours_at_service: float = 0.0
    description: Optional[str] = None
    is_completed: bool = False

class StatusUpdateRequest(BaseModel):
    status: CompressorStatus

# Supabase client — this router used to build its OWN client with a hardcoded
# fallback service-role key (a real credential, sitting in source) and would
# silently swap in a fake in-memory "mock" client if the connection failed,
# which could make broken DB connectivity look like "it worked, there's just
# no data" instead of failing loudly. Use the single shared client every other
# router uses instead — one client, one set of credentials, no hidden mock.
from app.supabase_client import supabase as _shared_supabase_client
from app.auth import get_current_user, require_role
from app.compressor_register import fields_from_register, load_register_units, sync_from_register, with_register
from app.audit import has_columns
from app.errors import server_error

#: Columns of a tracked compressor that the Equipment register owns (an update to them is ignored, not applied).
REGISTER_OWNED = ("name", "model", "location")

def get_supabase():
    return _shared_supabase_client

# Helper functions
def calculate_efficiency(running_hours: float, loaded_hours: float) -> float:
    """Calculate efficiency percentage"""
    if running_hours == 0:
        return 0.0
    efficiency = (loaded_hours / running_hours) * 100
    # Cap efficiency at 100%
    return min(round(efficiency, 1), 100.0)

def get_service_urgency(hours_until_service: float, avg_daily_hours: float = 8.0) -> ServiceUrgency:
    """Determine service urgency based on days remaining"""
    days_remaining = hours_until_service / avg_daily_hours
    
    if days_remaining <= 0:
        return ServiceUrgency.CRITICAL
    elif days_remaining <= 7:
        return ServiceUrgency.HIGH
    elif days_remaining <= 30:
        return ServiceUrgency.MEDIUM
    else:
        return ServiceUrgency.LOW

def generate_service_intervals(current_hours: float) -> List[int]:
    """Generate upcoming service intervals"""
    return [interval for interval in SERVICE_MILESTONES if interval > current_hours]

def calculate_daily_hours(previous_total: float, current_total: float) -> float:
    """Calculate daily hours from cumulative totals"""
    daily = current_total - previous_total
    daily = max(daily, 0)  # Ensure non-negative
    return round(daily, 2)

def validate_date_format(date_str: str) -> bool:
    """Validate date format (YYYY-MM-DD)"""
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False

def daily_hours_problem(previous_running: float, previous_loaded: float,
                        current_running: float, current_loaded: float) -> Optional[str]:
    """Why a cumulative reading cannot be saved against the previous totals, or None.

    Nothing is adjusted: an incompatible reading must be corrected by the operator,
    never silently clamped, because the clamped total would rewrite what the
    meter actually said.
    """
    if not (math.isfinite(current_running) and math.isfinite(current_loaded)):
        return "Running and loaded readings must be numbers."
    if current_running < 0 or current_loaded < 0:
        return "Readings cannot be negative."
    if current_loaded > current_running:
        return "Loaded meter cannot exceed the running meter."
    if current_running < previous_running:
        return f"Running meter ({current_running}) cannot be less than the previous total ({previous_running})."
    if current_loaded < previous_loaded:
        return f"Loaded meter ({current_loaded}) cannot be less than the previous total ({previous_loaded})."
    if current_loaded - previous_loaded > current_running - previous_running:
        return "Hours loaded since the previous reading exceed the hours run since then."
    return None

async def recalculate_subsequent_readings(compressor_id: str, from_date: str, supabase_client):
    """Recalculate all readings after the specified date"""
    try:
        # Get all readings after the specified date, sorted by date
        subsequent_readings = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .gt("date", from_date)\
            .order("date", desc=False)\
            .execute()
        
        if not subsequent_readings.data:
            return
        
        readings = subsequent_readings.data
        
        for i, reading in enumerate(readings):
            current_date = reading["date"]
            
            # Get previous reading
            if i == 0:
                # First subsequent reading - get the reading at from_date
                previous_reading = supabase_client.table(READINGS_TABLE)\
                    .select("*")\
                    .eq("compressor_id", compressor_id)\
                    .eq("date", from_date)\
                    .execute()
                
                if previous_reading.data and len(previous_reading.data) > 0:
                    prev = previous_reading.data[0]
                    previous_total_running = prev["total_running_hours"]
                    previous_total_loaded = prev["total_loaded_hours"]
                else:
                    # If no reading at from_date, get the latest before it
                    previous_reading = supabase_client.table(READINGS_TABLE)\
                        .select("*")\
                        .eq("compressor_id", compressor_id)\
                        .lt("date", from_date)\
                        .order("date", desc=True)\
                        .limit(1)\
                        .execute()
                    
                    if previous_reading.data and len(previous_reading.data) > 0:
                        prev = previous_reading.data[0]
                        previous_total_running = prev["total_running_hours"]
                        previous_total_loaded = prev["total_loaded_hours"]
                    else:
                        continue
            else:
                # Use the previous reading in our list
                prev = readings[i-1]
                previous_total_running = prev["total_running_hours"]
                previous_total_loaded = prev["total_loaded_hours"]
            
            # Calculate daily hours
            daily_running = reading["total_running_hours"] - previous_total_running
            daily_loaded = reading["total_loaded_hours"] - previous_total_loaded
            
            # Never clamp a later reading into different numbers: when the corrected
            # anchor no longer fits it, leave its stored daily hours untouched.
            if daily_running < 0 or daily_loaded < 0 or daily_loaded > daily_running:
                continue
            
            # Calculate efficiency
            efficiency = calculate_efficiency(daily_running, daily_loaded)
            
            # Update reading
            supabase_client.table(READINGS_TABLE)\
                .update({
                    "daily_running_hours": daily_running,
                    "daily_loaded_hours": daily_loaded,
                    "efficiency": efficiency,
                    "updated_at": datetime.utcnow().isoformat()
                })\
                .eq("id", reading["id"])\
                .execute()
            
    except Exception as e:
        logger.error(f"Error recalculating subsequent readings: {str(e)}")

# API Routes

@router.get("/", dependencies=[Depends(get_current_user)])
async def root():
    return {
        "message": "Compressor Tracking System API",
        "status": "online", 
        "version": "2.0.0",
        "endpoints": [
            "/api/compressors/compressors - GET/POST compressors",
            "/api/compressors/stats - GET system statistics",
            "/api/compressors/service-due - GET upcoming services",
            "/api/compressors/daily-entries/cumulative - POST daily entries",
            "/docs - API documentation"
        ]
    }

@router.get("/health")
async def health_check():
    return {"status": "healthy", "timestamp": datetime.utcnow().isoformat()}

# Compressor CRUD Operations
@router.get("/compressors", response_model=List[Dict[str, Any]], dependencies=[Depends(get_current_user)])
async def get_compressors(
    status: Optional[str] = None,
    location: Optional[str] = None,
    supabase_client = Depends(get_supabase)
):
    """Get all compressors with optional filtering.

    The compressors are the Equipment register's compressors: any that has no meter row yet is created here, and each
    unit's name, model and location are the register's (see app/compressor_register.py).
    """
    try:
        units = load_register_units(supabase_client)
        sync_from_register(supabase_client, units)

        query = supabase_client.table(COMPRESSORS_TABLE).select("*")
        
        if status:
            query = query.eq("status", status)
        
        result = query.order("created_at", desc=False).execute()
        
        # Return empty array if no data
        compressors = with_register(result.data if result.data else [], units)
        if location:
            # Filtered after the register's location is applied, since that is the location shown.
            compressors = [c for c in compressors if c.get("location") == location]
        
        # Add calculated efficiency for each compressor
        for compressor in compressors:
            running = compressor.get("total_running_hours", 0.0)
            loaded = compressor.get("total_loaded_hours", 0.0)
            compressor["efficiency"] = calculate_efficiency(running, loaded)
        
        return compressors
    except Exception as e:
        logger.error(f"Error fetching compressors: {str(e)}")
        # Was returning [] here — indistinguishable from "no compressors registered."
        raise server_error(e, "Loading compressors")

@router.get("/compressors/{compressor_id}", response_model=Dict[str, Any], dependencies=[Depends(get_current_user)])
async def get_compressor_by_id(
    compressor_id: str,
    supabase_client = Depends(get_supabase)
):
    """Get a specific compressor by ID"""
    try:
        result = supabase_client.table(COMPRESSORS_TABLE)\
            .select("*")\
            .eq("id", compressor_id)\
            .execute()
        
        if not result.data or len(result.data) == 0:
            raise HTTPException(status_code=404, detail="Compressor not found")
        
        compressor = result.data[0]
        if compressor.get("equipment_id") is not None:
            with_register([compressor], [u for u in load_register_units(supabase_client) if u.get("id") == compressor["equipment_id"]])
        else:
            compressor["equipment_code"] = None
        running = compressor.get("total_running_hours", 0.0)
        loaded = compressor.get("total_loaded_hours", 0.0)
        compressor["efficiency"] = calculate_efficiency(running, loaded)
        
        return compressor
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading compressor")

@router.post("/compressors", response_model=Dict[str, Any])
async def create_compressor(
    compressor: CompressorCreate,
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(get_current_user)):
    """Start tracking a compressor from the Equipment register (it also happens automatically when the list is read).

    Compressors are added in the Equipment register (category "Compressors"), not here. Asking for one that is already
    tracked returns the existing row.
    """
    if compressor.equipment_id is None:
        raise HTTPException(
            status_code=400,
            detail="Compressors are added in the Equipment register (category Compressors) and appear here automatically.",
        )
    try:
        unit = next((u for u in load_register_units(supabase_client) if u.get("id") == compressor.equipment_id), None)
        if unit is None:
            raise HTTPException(status_code=404, detail="That equipment is not in the Equipment register as a compressor.")

        existing = supabase_client.table(COMPRESSORS_TABLE).select("*").eq("equipment_id", compressor.equipment_id).execute()
        if existing.data:
            return {"success": True, "data": existing.data[0], "message": "Already tracked"}

        compressor_data = {
            **fields_from_register(unit),
            "capacity": "",
            "status": compressor.status.value,
            "color": compressor.color,
            "equipment_id": compressor.equipment_id,
            "initial_total_running": compressor.initial_total_running,
            "initial_total_loaded": compressor.initial_total_loaded,
            "total_running_hours": compressor.initial_total_running,
            "total_loaded_hours": compressor.initial_total_loaded,
            "manufacturer": compressor.manufacturer,
            "installation_date": compressor.installation_date,
            "last_service_date": compressor.last_service_date,
            "notes": compressor.notes,
        }
        result = supabase_client.table(COMPRESSORS_TABLE).insert(compressor_data).execute()
        if not (hasattr(result, "data") and result.data):
            raise HTTPException(status_code=500, detail="The compressor could not be saved.")
        return {"success": True, "data": result.data[0], "message": "Compressor created successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating compressor: {str(e)}")
        raise server_error(e, "Creating compressor")

@router.put("/compressors/{compressor_id}", response_model=Dict[str, Any])
async def update_compressor(
    compressor_id: str,
    compressor_update: CompressorUpdate,
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(get_current_user)):
    """Update a compressor"""
    try:
        update_data = compressor_update.model_dump(exclude_unset=True)
        # A compressor that belongs to a register item takes its name, model and location from the register; a change to
        # them here would be overwritten by the next sync, so it is left out and the response says so.
        current = supabase_client.table(COMPRESSORS_TABLE).select("equipment_id").eq("id", compressor_id).execute()
        ignored: List[str] = []
        if current.data and current.data[0].get("equipment_id") is not None:
            ignored = [k for k in REGISTER_OWNED if k in update_data]
            for k in ignored:
                update_data.pop(k)
        update_data["updated_at"] = datetime.utcnow().isoformat()

        result = supabase_client.table(COMPRESSORS_TABLE).update(update_data).eq("id", compressor_id).execute()
        note = f" ({', '.join(ignored)} come from the Equipment register and were not changed)" if ignored else ""

        if hasattr(result, 'data') and result.data:
            return {
                "success": True,
                "data": result.data[0],
                "ignored_fields": ignored,
                "message": f"Compressor updated successfully{note}"
            }
        else:
            return {
                "success": True,
                "ignored_fields": ignored,
                "message": f"Compressor updated successfully{note}"
            }
    except Exception as e:
        raise server_error(e, "Updating compressor")

@router.patch("/compressors/{compressor_id}/status", response_model=Dict[str, Any])
async def update_compressor_status(
    compressor_id: str,
    status_update: StatusUpdateRequest,
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(get_current_user)):
    """Update only the status of a compressor"""
    try:
        new_status = status_update.status.value
        
        # Update only the status
        update_data = {
            "status": new_status,
            "updated_at": datetime.utcnow().isoformat()
        }
        
        result = supabase_client.table(COMPRESSORS_TABLE)\
            .update(update_data)\
            .eq("id", compressor_id)\
            .execute()
        
        if hasattr(result, 'data') and result.data:
            return {
                "success": True,
                "data": result.data[0],
                "message": f"Compressor status updated to {new_status}"
            }
        else:
            return {
                "success": True,
                "message": "Compressor status updated"
            }
    except Exception as e:
        raise server_error(e, "Updating compressor status")

@router.delete("/compressors/{compressor_id}")
async def delete_compressor(
    compressor_id: str,
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(require_role('manager'))):
    """Delete a compressor (one that is not tied to the Equipment register; a register compressor reappears at once)."""
    try:
        current = supabase_client.table(COMPRESSORS_TABLE).select("equipment_id").eq("id", compressor_id).execute()
        if current.data and current.data[0].get("equipment_id") is not None:
            raise HTTPException(
                status_code=409,
                detail="This compressor comes from the Equipment register. Change its category or remove it there.",
            )
        supabase_client.table(COMPRESSORS_TABLE).delete().eq("id", compressor_id).execute()
        return {"success": True, "message": "Compressor deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting compressor")

# Daily Entry Operations
@router.post("/daily-entries/cumulative", response_model=Dict[str, Any])
async def create_daily_entry_cumulative(
    request: DailyUpdateRequest,
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(get_current_user)):
    """Create or update daily entry using cumulative hours with proper validation"""
    try:
        date_str = request.date
        compressor_id = request.compressor_id
        
        # Validate date format
        if not validate_date_format(date_str):
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
        
        date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
        if date_obj > today_harare():
            raise HTTPException(status_code=400, detail="Reading date cannot be in the future.")
        
        # Get compressor info
        compressor_result = supabase_client.table(COMPRESSORS_TABLE)\
            .select("*")\
            .eq("id", compressor_id)\
            .execute()
        
        if not compressor_result.data or len(compressor_result.data) == 0:
            raise HTTPException(status_code=404, detail="Compressor not found")
        
        compressor = compressor_result.data[0]
        
        # Get ALL readings for this compressor, sorted by date
        all_readings = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .order("date", desc=True)\
            .execute()
        
        readings = all_readings.data if all_readings.data else []
        
        # Find existing reading for this date
        existing_reading = None
        for reading in readings:
            if reading["date"] == date_str:
                existing_reading = reading
                break
        
        # Find previous reading (latest reading before this date)
        previous_reading = None
        for reading in readings:
            reading_date = datetime.strptime(reading["date"], "%Y-%m-%d").date()
            if reading_date < date_obj:
                previous_reading = reading
                break
        
        # Calculate daily hours
        if previous_reading:
            # We have a previous reading - calculate difference
            previous_total_running = previous_reading["total_running_hours"]
            previous_total_loaded = previous_reading["total_loaded_hours"]
            
            daily_running = request.current_total_running - previous_total_running
            daily_loaded = request.current_total_loaded - previous_total_loaded
            
            # Validate: Current totals must be >= previous totals
            if request.current_total_running < previous_total_running:
                raise HTTPException(
                    status_code=400, 
                    detail=f"Current running hours ({request.current_total_running}) cannot be less than previous reading's total ({previous_total_running})"
                )
            if request.current_total_loaded < previous_total_loaded:
                raise HTTPException(
                    status_code=400,
                    detail=f"Current loaded hours ({request.current_total_loaded}) cannot be less than previous reading's total ({previous_total_loaded})"
                )
            
        else:
            # No previous reading - use compressor's initial totals
            previous_total_running = compressor.get("initial_total_running", 0.0) or 0.0
            previous_total_loaded = compressor.get("initial_total_loaded", 0.0) or 0.0
            
            daily_running = request.current_total_running - previous_total_running
            daily_loaded = request.current_total_loaded - previous_total_loaded
            
            # Validate first reading
            if request.current_total_running < previous_total_running:
                raise HTTPException(
                    status_code=400,
                    detail=f"Initial running hours ({request.current_total_running}) cannot be less than initial total ({previous_total_running})"
                )
            if request.current_total_loaded < previous_total_loaded:
                raise HTTPException(
                    status_code=400,
                    detail=f"Initial loaded hours ({request.current_total_loaded}) cannot be less than initial total ({previous_total_loaded})"
                )
        
        # Reject an incompatible reading outright — never clamp it into a different meter value.
        problem = daily_hours_problem(
            previous_total_running, previous_total_loaded,
            request.current_total_running, request.current_total_loaded,
        )
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        daily_running = round(request.current_total_running - previous_total_running, 2)
        daily_loaded = round(request.current_total_loaded - previous_total_loaded, 2)
        
        # Calculate efficiency
        efficiency = calculate_efficiency(daily_running, daily_loaded)
        
        # Create reading entry
        reading_data = {
            "id": existing_reading["id"] if existing_reading else str(uuid.uuid4()),
            "compressor_id": compressor_id,
            "date": date_str,
            "total_running_hours": request.current_total_running,
            "total_loaded_hours": request.current_total_loaded,
            "daily_running_hours": daily_running,
            "daily_loaded_hours": daily_loaded,
            "efficiency": efficiency,
            # Omitted optional measurements keep the stored values on an existing reading.
            "pressure": request.pressure if request.pressure is not None else (existing_reading.get("pressure") if existing_reading else 0.0),
            "temperature": request.temperature if request.temperature is not None else (existing_reading.get("temperature") if existing_reading else 0.0),
            "notes": request.notes if request.notes is not None else (existing_reading.get("notes") if existing_reading else None),
            "updated_at": datetime.utcnow().isoformat()
        }
        
        # If there's an existing reading, also add created_at
        if existing_reading:
            reading_data["created_at"] = existing_reading["created_at"]
        else:
            reading_data["created_at"] = datetime.utcnow().isoformat()
        
        # Save to database
        try:
            if existing_reading:
                # Update existing reading
                result = supabase_client.table(READINGS_TABLE)\
                    .update(reading_data)\
                    .eq("id", existing_reading["id"])\
                    .execute()
            else:
                # Insert new reading
                result = supabase_client.table(READINGS_TABLE).insert(reading_data).execute()
        except Exception as db_error:
            error_str = str(db_error)
            if "violates check constraint" in error_str:
                if "chk_daily_loaded_positive" in error_str:
                    # A zero-change day can trip this stricter DB check; the meter values
                    # themselves are valid and stay exactly as entered — retry unchanged.
                    reading_data["updated_at"] = datetime.utcnow().isoformat()
                    
                    # Retry the operation
                    if existing_reading:
                        result = supabase_client.table(READINGS_TABLE)\
                            .update(reading_data)\
                            .eq("id", existing_reading["id"])\
                            .execute()
                    else:
                        result = supabase_client.table(READINGS_TABLE).insert(reading_data).execute()
                else:
                    raise HTTPException(status_code=400, detail=f"Database constraint error: {error_str}")
            else:
                raise
        
        # Update compressor's latest totals if this is the most recent reading
        latest_reading = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .order("date", desc=True)\
            .limit(1)\
            .execute()
        
        if latest_reading.data and len(latest_reading.data) > 0:
            latest = latest_reading.data[0]
            if latest["date"] == date_str:
                update_result = supabase_client.table(COMPRESSORS_TABLE)\
                    .update({
                        "total_running_hours": request.current_total_running,
                        "total_loaded_hours": request.current_total_loaded,
                        "updated_at": datetime.utcnow().isoformat()
                    })\
                    .eq("id", compressor_id)\
                    .execute()
        
        # Check for service due
        await check_and_update_service_due(compressor_id, request.current_total_running, supabase_client)
        
        return {
            "success": True,
            "data": reading_data,
            "message": "Daily entry saved successfully"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating daily entry: {str(e)}")
        raise server_error(e, "Creating daily entry")

def _reading_on(supabase_client, compressor_id: str, date_str: str) -> Optional[Dict[str, Any]]:
    """The saved reading for one compressor on one date, or None."""
    result = supabase_client.table(READINGS_TABLE).select("*")\
        .eq("compressor_id", compressor_id).eq("date", date_str).execute()
    return result.data[0] if result.data else None


def _neighbour_reading(supabase_client, compressor_id: str, date_str: str, *, before: bool) -> Optional[Dict[str, Any]]:
    """The nearest saved reading strictly before (or after) `date_str`, or None."""
    query = supabase_client.table(READINGS_TABLE)\
        .select("id,date,total_running_hours,total_loaded_hours,updated_at")\
        .eq("compressor_id", compressor_id)
    query = query.lt("date", date_str) if before else query.gt("date", date_str)
    result = query.order("date", desc=before).limit(1).execute()
    return result.data[0] if result.data else None


@router.get("/readings/month", dependencies=[Depends(get_current_user)])
async def get_readings_for_month(
    month: str,
    supabase_client = Depends(get_supabase),
):
    """One bounded fleet read for the Month grid.

    Args:
        month: Calendar month as YYYY-MM (Harare dates, as stored).

    Returns:
        Every tracked compressor with its predecessor reading before the month, its
        in-month cumulative readings and its completed services. Loading it takes one
        compressors query, one in-month readings query, one completed-services query,
        and one single-row predecessor query per unit.
    """
    try:
        start = datetime.strptime(f"{month}-01", "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid month. Use YYYY-MM.")
    try:
        month_end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        units_result = supabase_client.table(COMPRESSORS_TABLE)\
            .select("id,name,status,initial_total_running,initial_total_loaded,total_running_hours,total_loaded_hours")\
            .order("created_at", desc=False).execute()
        units = units_result.data or []
        readings_result = supabase_client.table(READINGS_TABLE)\
            .select("compressor_id,date,total_running_hours,total_loaded_hours,updated_at")\
            .gte("date", start.isoformat()).lte("date", month_end.isoformat())\
            .order("date", desc=False).execute()
        by_unit: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in (readings_result.data or []):
            by_unit[str(row.get("compressor_id"))].append(row)
        completions_result = supabase_client.table(SERVICE_RECORDS_TABLE)\
            .select("compressor_id,running_hours_at_service,service_type")\
            .eq("is_completed", True).execute()
        completions: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in (completions_result.data or []):
            completions[str(row.get("compressor_id"))].append({
                "at_hours": row.get("running_hours_at_service"),
                "service_type": row.get("service_type"),
            })
        payload_units = []
        for unit in units:
            unit_id = str(unit.get("id"))
            predecessor = _neighbour_reading(supabase_client, unit_id, start.isoformat(), before=True)
            payload_units.append({
                "compressor_id": unit.get("id"),
                "name": unit.get("name"),
                "status": unit.get("status"),
                "initial_running": unit.get("initial_total_running"),
                "initial_loaded": unit.get("initial_total_loaded"),
                "predecessor": (
                    {"date": predecessor.get("date"),
                     "total_running_hours": predecessor.get("total_running_hours"),
                     "total_loaded_hours": predecessor.get("total_loaded_hours")}
                    if predecessor else None
                ),
                "readings": by_unit.get(unit_id, []),
                "completions": completions.get(unit_id, []),
            })
        return {
            "month": month,
            "days_in_month": month_end.day,
            "milestones": SERVICE_MILESTONES,
            "units": payload_units,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error loading month readings: {str(e)}")
        raise server_error(e, "Loading month readings")


@router.post("/readings/day/batch", response_model=Dict[str, Any])
async def save_day_readings(
    request: DayBatchRequest,
    supabase_client = Depends(get_supabase),
    current_user: dict = Depends(get_current_user),
):
    """Save one date's cumulative meters for the whole fleet, row by row.

    Each row gets its own outcome: saved; needs_correction (invalid or incompatible,
    nothing written); or conflict (changed since the operator saw it, nothing written).
    So a partly corrected day never looks like a fully saved one. Nothing is clamped,
    and optional measurements (pressure, temperature, notes) are never touched.
    """
    if not validate_date_format(request.date):
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    date_obj = datetime.strptime(request.date, "%Y-%m-%d").date()
    if date_obj > today_harare():
        raise HTTPException(status_code=400, detail="Reading date cannot be in the future.")
    if len(request.readings) > 250:
        raise HTTPException(status_code=400, detail="Too many readings in one save.")
    outcomes: List[Dict[str, Any]] = []
    for row in request.readings:
        outcome: Dict[str, Any] = {"compressor_id": row.compressor_id}
        try:
            unit_rows = supabase_client.table(COMPRESSORS_TABLE).select("*").eq("id", row.compressor_id).execute()
            if not unit_rows.data:
                outcomes.append({**outcome, "status": "needs_correction", "message": "That compressor is no longer in the register."})
                continue
            unit = unit_rows.data[0]
            previous = _neighbour_reading(supabase_client, row.compressor_id, request.date, before=True)
            if previous:
                prev_running = previous.get("total_running_hours") or 0.0
                prev_loaded = previous.get("total_loaded_hours") or 0.0
                prev_label = f"the previous reading on {previous.get('date')}"
            else:
                prev_running = unit.get("initial_total_running") or 0.0
                prev_loaded = unit.get("initial_total_loaded") or 0.0
                prev_label = "the starting meter"
            if math.isfinite(row.running) and row.running < prev_running:
                outcomes.append({**outcome, "status": "needs_correction", "message": (
                    f"Below {prev_label} ({prev_running} h). A lower meter needs review — check for a meter "
                    "reset or replacement and record the evidence before changing it.")})
                continue
            if math.isfinite(row.loaded) and row.loaded < prev_loaded:
                outcomes.append({**outcome, "status": "needs_correction", "message": (
                    f"Loaded meter below {prev_label} ({prev_loaded} h). A lower meter needs review — check "
                    "for a meter reset or replacement and record the evidence before changing it.")})
                continue
            problem = daily_hours_problem(prev_running, prev_loaded, row.running, row.loaded)
            if problem:
                outcomes.append({**outcome, "status": "needs_correction", "message": problem})
                continue
            existing = _reading_on(supabase_client, row.compressor_id, request.date)
            if row.expected_updated_at is not None and (
                existing is None or str(existing.get("updated_at")) != str(row.expected_updated_at)
            ):
                outcomes.append({**outcome, "status": "conflict", "message": (
                    "This reading changed since you opened it. Reload the day before saving over it.")})
                continue
            following = _neighbour_reading(supabase_client, row.compressor_id, request.date, before=False)
            if following and (row.running > (following.get("total_running_hours") or 0.0)
                              or row.loaded > (following.get("total_loaded_hours") or 0.0)):
                outcomes.append({**outcome, "status": "needs_correction", "message": (
                    f"Above the next saved reading on {following.get('date')} — correct one of them.")})
                continue
            daily_running = round(row.running - prev_running, 2)
            daily_loaded = round(row.loaded - prev_loaded, 2)
            now = datetime.utcnow().isoformat()
            meter_fields = {
                "total_running_hours": row.running,
                "total_loaded_hours": row.loaded,
                "daily_running_hours": daily_running,
                "daily_loaded_hours": daily_loaded,
                "efficiency": calculate_efficiency(daily_running, daily_loaded),
                "updated_at": now,
            }
            if existing:
                supabase_client.table(READINGS_TABLE).update(meter_fields).eq("id", existing["id"]).execute()
                saved_id = existing["id"]
            else:
                new_row = {"id": str(uuid.uuid4()), "compressor_id": row.compressor_id,
                           "date": request.date, "created_at": now, **meter_fields}
                supabase_client.table(READINGS_TABLE).insert(new_row).execute()
                saved_id = new_row["id"]
            note = None
            if following:
                next_running = round((following.get("total_running_hours") or 0.0) - row.running, 2)
                next_loaded = round((following.get("total_loaded_hours") or 0.0) - row.loaded, 2)
                if next_running >= 0 and next_loaded >= 0 and next_loaded <= next_running:
                    supabase_client.table(READINGS_TABLE).update({
                        "daily_running_hours": next_running,
                        "daily_loaded_hours": next_loaded,
                        "efficiency": calculate_efficiency(next_running, next_loaded),
                        "updated_at": now,
                    }).eq("id", following["id"]).execute()
                else:
                    note = (f"Saved, but the reading on {following.get('date')} no longer fits these "
                            "meters and needs review.")
            latest = _neighbour_reading(supabase_client, row.compressor_id, "9999-12-31", before=True)
            if latest and latest.get("date") == request.date:
                supabase_client.table(COMPRESSORS_TABLE).update({
                    "total_running_hours": row.running,
                    "total_loaded_hours": row.loaded,
                    "updated_at": now,
                }).eq("id", row.compressor_id).execute()
            await check_and_update_service_due(row.compressor_id, row.running, supabase_client)
            outcomes.append({**outcome, "status": "saved", "running": row.running, "loaded": row.loaded,
                             "updated_at": now, "id": saved_id, **({"message": note} if note else {})})
        except Exception as row_error:
            logger.error(f"Error saving day reading for {row.compressor_id}: {str(row_error)}")
            outcomes.append({**outcome, "status": "error",
                             "message": "This save was not confirmed. Reload the day to check what was saved."})
    return {"success": True, "date": request.date, "outcomes": outcomes}


@router.get("/readings/{compressor_id}", dependencies=[Depends(get_current_user)])
async def get_compressor_readings(
    compressor_id: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    supabase_client = Depends(get_supabase)
):
    """Get all readings for a specific compressor"""
    try:
        query = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .order("date", desc=False)
        
        query = apply_date_range(query, "date", start_date, end_date)
        
        result = query.execute()
        
        return {
            "success": True,
            "data": result.data if result.data else [],
            "count": len(result.data) if result.data else 0
        }
    except Exception as e:
        logger.error(f"Error fetching readings: {str(e)}")
        # Was returning 200 with success:False — a real status code is a guarantee
        # every caller gets, not just the ones that remember to check the body.
        raise server_error(e, "Loading compressor readings")

@router.get("/readings/{compressor_id}/detailed", dependencies=[Depends(get_current_user)])
async def get_detailed_readings(
    compressor_id: str,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    supabase_client = Depends(get_supabase)
):
    """Get detailed readings with calculated daily values"""
    try:
        query = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .order("date", desc=False)
        
        query = apply_date_range(query, "date", start_date, end_date)
        
        result = query.execute()
        
        if not result.data:
            return {
                "success": True,
                "data": [],
                "message": "No readings found"
            }
        
        # Get compressor initial totals
        compressor_result = supabase_client.table(COMPRESSORS_TABLE)\
            .select("initial_total_running, initial_total_loaded")\
            .eq("id", compressor_id)\
            .execute()
        
        initial_running = 0.0
        initial_loaded = 0.0
        if compressor_result.data and len(compressor_result.data) > 0:
            initial_running = compressor_result.data[0].get("initial_total_running", 0.0) or 0.0
            initial_loaded = compressor_result.data[0].get("initial_total_loaded", 0.0) or 0.0
        
        # Add calculated totals
        readings = result.data
        cumulative_running = initial_running
        cumulative_loaded = initial_loaded
        
        for reading in readings:
            # Add calculated values
            reading["cumulative_running"] = cumulative_running + reading.get("daily_running_hours", 0)
            reading["cumulative_loaded"] = cumulative_loaded + reading.get("daily_loaded_hours", 0)
            
            # Update running totals
            cumulative_running = reading["cumulative_running"]
            cumulative_loaded = reading["cumulative_loaded"]
        
        total_running_hours = sum(r.get("daily_running_hours", 0) for r in readings)
        total_loaded_hours = sum(r.get("daily_loaded_hours", 0) for r in readings)
        
        return {
            "success": True,
            "data": readings,
            "count": len(readings),
            "initial_running_hours": initial_running,
            "initial_loaded_hours": initial_loaded,
            "total_running_hours": total_running_hours,
            "total_loaded_hours": total_loaded_hours,
            "overall_efficiency": calculate_efficiency(total_running_hours, total_loaded_hours) if total_running_hours > 0 else 0
        }
    except Exception as e:
        logger.error(f"Error fetching detailed readings: {str(e)}")
        raise server_error(e, "Loading detailed readings")

@router.get("/readings/date/{date}", dependencies=[Depends(get_current_user)])
async def get_readings_by_date(
    date: str,
    supabase_client = Depends(get_supabase)
):
    """Get all readings for a specific date"""
    try:
        if not validate_date_format(date):
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
        
        result = supabase_client.table(READINGS_TABLE)\
            .select("*")\
            .eq("date", date)\
            .execute()
        
        return {
            "success": True,
            "data": result.data if result.data else [],
            "count": len(result.data) if result.data else 0
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching readings by date: {str(e)}")
        raise server_error(e, "Loading readings")

async def check_and_update_service_due(compressor_id: str, current_hours: float, supabase_client):
    """Check if service is due and update maintenance schedule"""
    try:
        # Get compressor info
        compressor_result = supabase_client.table(COMPRESSORS_TABLE)\
            .select("name")\
            .eq("id", compressor_id)\
            .execute()
        
        if not compressor_result.data:
            return
        
        compressor_name = compressor_result.data[0].get("name", "Unknown")
        
        # Get service intervals
        intervals_result = supabase_client.table(SERVICE_INTERVALS_TABLE)\
            .select("*")\
            .order("interval_hours")\
            .execute()
        
        if not intervals_result.data:
            return
        
        intervals = intervals_result.data
        
        # Find next service interval
        next_interval = None
        for interval in intervals:
            if interval["interval_hours"] > current_hours:
                next_interval = interval
                break
        
        if not next_interval:
            return
        
        hours_remaining = next_interval["interval_hours"] - current_hours
        days_remaining = max(0, int(hours_remaining / 8))  # Assuming 8 hours/day
        
        # Determine urgency
        if days_remaining <= 0:
            urgency = "critical"
        elif days_remaining <= 7:
            urgency = "high"
        elif days_remaining <= 30:
            urgency = "medium"
        else:
            urgency = "low"
        
        # Update or create maintenance schedule
        maintenance_data = {
            "compressor_id": compressor_id,
            "service_type": f"{next_interval['interval_hours']} Hour Service",
            "service_interval_hours": next_interval["interval_hours"],
            "next_service_date": (datetime.now() + timedelta(days=days_remaining)).date().isoformat(),
            "estimated_service_date": (datetime.now() + timedelta(days=days_remaining)).date().isoformat(),
            "urgency": urgency,
            "is_active": True,
            "updated_at": datetime.utcnow().isoformat()
        }
        
        # Check if maintenance schedule already exists
        existing_schedule = supabase_client.table(MAINTENANCE_SCHEDULE_TABLE)\
            .select("*")\
            .eq("compressor_id", compressor_id)\
            .eq("service_interval_hours", next_interval["interval_hours"])\
            .execute()
        
        if existing_schedule.data and len(existing_schedule.data) > 0:
            # Update existing
            supabase_client.table(MAINTENANCE_SCHEDULE_TABLE)\
                .update(maintenance_data)\
                .eq("compressor_id", compressor_id)\
                .eq("service_interval_hours", next_interval["interval_hours"])\
                .execute()
        else:
            # Create new
            maintenance_data["id"] = str(uuid.uuid4())
            maintenance_data["created_at"] = datetime.utcnow().isoformat()
            supabase_client.table(MAINTENANCE_SCHEDULE_TABLE).insert(maintenance_data).execute()
        
        # Create alert if urgent
        if urgency in ["critical", "high"]:
            alert_data = {
                "id": str(uuid.uuid4()),
                "compressor_id": compressor_id,
                "alert_type": "maintenance_due",
                "title": f"Service Due for {compressor_name}",
                "message": f"{compressor_name} is due for {next_interval['interval_hours']} hour service in {days_remaining} days. Current hours: {current_hours}",
                "severity": "critical" if urgency == "critical" else "warning",
                "is_read": False,
                "is_resolved": False,
                "created_at": datetime.utcnow().isoformat(),
                "updated_at": datetime.utcnow().isoformat()
            }
            supabase_client.table(ALERTS_TABLE).insert(alert_data).execute()
            
    except Exception as e:
        logger.error(f"Error checking service due: {str(e)}")

# Statistics
@router.get("/stats", dependencies=[Depends(get_current_user)])
async def get_stats(supabase_client = Depends(get_supabase)):
    """Get system statistics"""
    try:
        # Get all compressors
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []
        
        if not compressors:
            return {
                "total_compressors": 0,
                "total_running_hours": 0.0,
                "total_loaded_hours": 0.0,
                "avg_efficiency": 0.0,
                "active_compressors": 0,
                "upcoming_services": 0,
                "urgent_alerts": 0
            }
        
        total_compressors = len(compressors)
        total_running_hours = sum(c.get("total_running_hours", 0) for c in compressors)
        total_loaded_hours = sum(c.get("total_loaded_hours", 0) for c in compressors)
        
        # Calculate active compressors (running or standby)
        active_compressors = sum(1 for c in compressors if c.get("status") in ["running", "standby"])
        
        # Calculate average efficiency from recent readings
        all_efficiencies = []
        for compressor in compressors:
            # For simplicity, calculate efficiency from totals
            running = compressor.get("total_running_hours", 0)
            loaded = compressor.get("total_loaded_hours", 0)
            if running > 0:
                all_efficiencies.append((loaded / running) * 100)
        
        avg_efficiency = round(sum(all_efficiencies) / len(all_efficiencies), 1) if all_efficiencies else 0.0
        
        # Calculate upcoming services
        upcoming_services = 0
        for compressor in compressors:
            current_hours = compressor.get("total_running_hours", 0)
            intervals = generate_service_intervals(current_hours)
            if intervals:
                next_service = intervals[0]
                hours_remaining = next_service - current_hours
                if hours_remaining <= 240:  # 30 days at 8 hours/day
                    upcoming_services += 1
        
        return {
            "total_compressors": total_compressors,
            "total_running_hours": round(total_running_hours, 1),
            "total_loaded_hours": round(total_loaded_hours, 1),
            "avg_efficiency": avg_efficiency,
            "active_compressors": active_compressors,
            "upcoming_services": upcoming_services,
            "urgent_alerts": 0  # Placeholder
        }
    except Exception as e:
        logger.error(f"Error calculating statistics: {str(e)}")
        raise server_error(e, "Calculating statistics")

@router.get("/service-due", dependencies=[Depends(get_current_user)])
async def get_service_due(supabase_client = Depends(get_supabase)):
    """Get compressors with upcoming services"""
    try:
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []
        
        service_due_list = []
        
        for compressor in compressors:
            current_hours = compressor.get("total_running_hours", 0)
            service_intervals = generate_service_intervals(current_hours)
            
            if not service_intervals:
                continue
            
            next_service = service_intervals[0]
            hours_remaining = next_service - current_hours
            days_remaining = max(0, int(hours_remaining / 8))  # Assuming 8 hours/day
            
            urgency_level = get_service_urgency(hours_remaining)
            
            service_due_list.append({
                "compressor_id": compressor["id"],
                "compressor_name": compressor["name"],
                "current_hours": current_hours,
                "next_service_hours": next_service,
                "hours_remaining": hours_remaining,
                "days_remaining": days_remaining,
                "urgency": urgency_level.value,
                "service_interval": next_service
            })
        
        # Sort by urgency
        urgency_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        service_due_list.sort(key=lambda x: urgency_order.get(x["urgency"], 4))
        
        return service_due_list
    except Exception as e:
        logger.error(f"Error checking service due: {str(e)}")
        raise server_error(e, "Checking service due")

# Analytics endpoints
@router.get("/analytics/performance-metrics", dependencies=[Depends(get_current_user)])
async def get_performance_metrics(
    period_days: int = Query(30, description="Period in days"),
    supabase_client = Depends(get_supabase)
):
    """Get performance metrics"""
    try:
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []

        metrics = []
        for compressor in compressors:
            # Get readings for this compressor
            readings_result = supabase_client.table(READINGS_TABLE)\
                .select("*")\
                .eq("compressor_id", compressor["id"])\
                .order("date", desc=True)\
                .execute()
            
            readings = readings_result.data if readings_result.data else []
            
            if not readings:
                # No data yet for this compressor
                metrics.append({
                    "compressor_id": compressor["id"],
                    "compressor_name": compressor["name"],
                    "avg_efficiency": 0.0,
                    "avg_daily_running_hours": 0.0,
                    "avg_daily_loaded_hours": 0.0,
                    "total_running_hours": compressor.get("total_running_hours", 0),
                    "total_loaded_hours": compressor.get("total_loaded_hours", 0),
                    "avg_pressure": 0.0,
                    "avg_temperature": 0.0,
                    "downtime_percentage": 0.0,
                    "service_count": 0
                })
                continue
            
            # Calculate metrics from actual readings
            total_readings = len(readings)
            total_running = sum(r.get("daily_running_hours", 0) for r in readings)
            total_loaded = sum(r.get("daily_loaded_hours", 0) for r in readings)
            efficiencies = [r.get("efficiency", 0) for r in readings if r.get("efficiency", 0) > 0]
            
            avg_efficiency = sum(efficiencies) / len(efficiencies) if efficiencies else 0
            avg_daily_running = total_running / total_readings if total_readings > 0 else 0
            avg_daily_loaded = total_loaded / total_readings if total_readings > 0 else 0
            
            # Calculate downtime (days with 0 running hours)
            zero_running_days = sum(1 for r in readings if r.get("daily_running_hours", 0) == 0)
            downtime_percentage = (zero_running_days / total_readings * 100) if total_readings > 0 else 0
            
            metrics.append({
                "compressor_id": compressor["id"],
                "compressor_name": compressor["name"],
                "avg_efficiency": round(avg_efficiency, 1),
                "avg_daily_running_hours": round(avg_daily_running, 1),
                "avg_daily_loaded_hours": round(avg_daily_loaded, 1),
                "total_running_hours": compressor.get("total_running_hours", 0),
                "total_loaded_hours": compressor.get("total_loaded_hours", 0),
                "avg_pressure": 0.0,  # Will be calculated when we have pressure data
                "avg_temperature": 0.0,  # Will be calculated when we have temperature data
                "downtime_percentage": round(downtime_percentage, 1),
                "service_count": 0  # Will be calculated when we have service data
            })
        
        return metrics
    except Exception as e:
        logger.error(f"Error getting performance metrics: {str(e)}")
        raise server_error(e, "Loading performance metrics")

@router.get("/analytics/trends", dependencies=[Depends(get_current_user)])
async def get_trend_analysis(
    period: str = Query('monthly', description="Period for trends: monthly, weekly, quarterly"),
    supabase_client = Depends(get_supabase)
):
    """Get trend analysis data"""
    try:
        # Check if we have any readings at all
        readings_result = supabase_client.table(READINGS_TABLE).select("*").limit(1).execute()
        
        if not readings_result.data or len(readings_result.data) == 0:
            # Return proper structure with empty array and success message
            return {
                "success": True,
                "data": [],
                "message": "No trend data available yet. Data will appear after daily entries.",
                "has_data": False
            }
        
        # If there's data, implement trend analysis
        # Get all compressors
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []
        
        trends = []
        
        for compressor in compressors:
            # Get readings for this compressor
            readings_result = supabase_client.table(READINGS_TABLE)\
                .select("*")\
                .eq("compressor_id", compressor["id"])\
                .order("date", desc=True)\
                .execute()
            
            readings = readings_result.data if readings_result.data else []
            
            if not readings or len(readings) < 2:
                continue  # Need at least 2 readings for trend analysis
            
            # Calculate trend metrics
            if len(readings) >= 7:  # Enough data for weekly trend
                recent = readings[:7]
                older = readings[7:14] if len(readings) >= 14 else []
                
                if older:
                    recent_efficiency = sum(r.get("efficiency", 0) for r in recent) / len(recent)
                    older_efficiency = sum(r.get("efficiency", 0) for r in older) / len(older)
                    
                    efficiency_trend = "stable"
                    if recent_efficiency > older_efficiency + 5:
                        efficiency_trend = "improving"
                    elif recent_efficiency < older_efficiency - 5:
                        efficiency_trend = "declining"
                    
                    trends.append({
                        "compressor_id": compressor["id"],
                        "compressor_name": compressor["name"],
                        "period": period,
                        "avg_efficiency": round(recent_efficiency, 1),
                        "total_running_hours": sum(r.get("daily_running_hours", 0) for r in recent),
                        "total_loaded_hours": sum(r.get("daily_loaded_hours", 0) for r in recent),
                        "efficiency_trend": efficiency_trend,
                        "has_data": True
                    })
        
        return {
            "success": True,
            "data": trends,
            "message": f"Found {len(trends)} trends" if trends else "No trend data available",
            "has_data": len(trends) > 0
        }
        
    except Exception as e:
        # Was returning a 200 with success:false here — indistinguishable from a
        # genuinely empty trends dataset to any caller checking the HTTP status, the
        # exact "never fake a 200 on failure" anti-pattern named in
        # ENGINEERING_STANDARDS.md #2. Re-raise instead (2026-08-31).
        logger.error(f"Error getting trend analysis: {str(e)}")
        raise server_error(e, "Loading trend analysis")

@router.get("/analytics/comparison", dependencies=[Depends(get_current_user)])
async def get_comparison_analytics(
    metric: str = Query('efficiency', description="Metric for comparison: efficiency, running_hours, loaded_hours"),
    supabase_client = Depends(get_supabase)
):
    """Get comparison analytics for compressors"""
    try:
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []

        comparison_data = []

        for compressor in compressors:
            running = compressor.get("total_running_hours", 0)
            loaded = compressor.get("total_loaded_hours", 0)
            
            if metric == 'efficiency':
                value = calculate_efficiency(running, loaded) if running > 0 else 0
            elif metric == 'running_hours':
                value = running
            elif metric == 'loaded_hours':
                value = loaded
            else:
                value = 0

            # Determine rating based on value
            if metric == 'efficiency':
                if value >= 80:
                    rating = "Excellent"
                elif value >= 60:
                    rating = "Good"
                elif value >= 40:
                    rating = "Fair"
                else:
                    rating = "Poor"
            else:
                # For hours metrics
                if value > 2000:
                    rating = "Very High"
                elif value > 1000:
                    rating = "High"
                elif value > 500:
                    rating = "Medium"
                else:
                    rating = "Low"

            comparison_data.append({
                "compressor_id": compressor["id"],
                "compressor_name": compressor["name"],
                "location": compressor.get("location", "Unknown"),
                "value": round(value, 1),
                "rating": rating
            })

        # Sort by value in descending order
        comparison_data.sort(key=lambda x: x["value"], reverse=True)

        return {
            "success": True,
            "data": comparison_data,
            "message": f"Comparison data for {metric}",
            "count": len(comparison_data)
        }

    except Exception as e:
        # Same anti-pattern as get_trend_analysis above — was a fake 200 on failure.
        # Re-raise instead (2026-08-31).
        logger.error(f"Error getting comparison analytics: {str(e)}")
        raise server_error(e, "Loading comparison analytics")

@router.get("/management/summary", dependencies=[Depends(get_current_user)])
async def get_management_summary(supabase_client = Depends(get_supabase)):
    """Get management summary"""
    try:
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []
        
        # Calculate statistics
        status_counts = count_by(compressors, 'status', default='unknown')
        location_counts = count_by(compressors, 'location', default='Unknown')
        
        return {
            "success": True,
            "total_compressors": len(compressors),
            "status_distribution": status_counts,
            "location_distribution": location_counts,
            "total_hours_by_location": {},
            "age_distribution": {
                "less_than_year": len(compressors),
                "1_3_years": 0,
                "3_5_years": 0,
                "more_than_5": 0
            },
            "unread_alerts": 0,
            "recent_alerts": [],
            "recent_services": [],
            "message": "Management summary loaded successfully"
        }
    except Exception as e:
        # Same anti-pattern as get_trend_analysis above — was a fake 200 on failure.
        # Re-raise instead (2026-08-31).
        logger.error(f"Error getting management summary: {str(e)}")
        raise server_error(e, "Loading management summary")

# Export/Import endpoints
@router.post("/export")
async def export_data(
    supabase_client = Depends(get_supabase),
    current_user: dict = Depends(get_current_user),
):
    """Export data to CSV format"""
    try:
        # Get all compressors data
        compressors_result = supabase_client.table(COMPRESSORS_TABLE).select("*").execute()
        compressors = compressors_result.data if compressors_result.data else []
        
        # Create CSV content
        csv_content = "Name,Model,Capacity,Status,Location,Total Running Hours,Total Loaded Hours,Efficiency\n"
        
        for compressor in compressors:
            running = compressor.get("total_running_hours", 0)
            loaded = compressor.get("total_loaded_hours", 0)
            efficiency = calculate_efficiency(running, loaded)
            
            csv_content += f"{compressor.get('name', '')},{compressor.get('model', '')},"
            csv_content += f"{compressor.get('capacity', '')},{compressor.get('status', '')},"
            csv_content += f"{compressor.get('location', '')},{running},{loaded},{efficiency}\n"
        
        # Create response
        return StreamingResponse(
            iter([csv_content]),
            media_type="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=compressor_export.csv",
                "Content-Type": "text/csv"
            }
        )
        
    except Exception as e:
        logger.error(f"Error exporting data: {str(e)}")
        raise server_error(e, "Exporting data")

@router.post("/import")
@limiter.limit("10/minute")
async def import_data(
    request: Request,
    file: UploadFile = File(...),
    supabase_client = Depends(get_supabase)
, current_user: dict = Depends(get_current_user)):
    """Retired. A file used to create compressors here; they now come from the Equipment register."""
    raise HTTPException(
        status_code=410,
        detail="Compressors are added in the Equipment register (category Compressors) and appear here automatically.",
    )

@router.post("/service-records")
async def create_service_record(
    service_record: ServiceRecordCreate,
    supabase_client = Depends(get_supabase),
    current_user: dict = Depends(get_current_user),
):
    """Create a service record"""
    try:
        # Add metadata
        data = service_record.model_dump()
        data["id"] = str(uuid.uuid4())
        data["created_at"] = datetime.utcnow().isoformat()

        # Insert into database
        result = supabase_client.table(SERVICE_RECORDS_TABLE).insert(data).execute()

        return {
            "success": True,
            "data": data,
            "message": "Service record created successfully"
        }
        
    except Exception as e:
        logger.error(f"Error creating service record: {str(e)}")
        raise server_error(e, "Creating service record")

def routine_marker(equipment_id: int) -> str:
    return f"{ROUTINE_MARKER_PREFIX}{equipment_id}"


def _next_monday(today: date) -> date:
    return today + timedelta(days=(7 - today.weekday()) % 7 or 7)


def ensure_weekly_routine_schedules(supabase_client, today: Optional[date] = None) -> Dict[str, Any]:
    """Give every register compressor an active weekly routine schedule, creating the missing ones.

    The schedules live in maintenance_schedules, so the ordinary generation run raises their work
    orders — a routine that only exists if somebody opens the compressors page is not a schedule.
    Idempotent: a compressor whose marker exists (active or deliberately paused) is skipped, as is
    one whose meter row is offline. Raises on DB failure — the caller decides how loud to be.
    """
    today = today or today_harare()
    units = load_register_units(supabase_client)
    rows = supabase_client.table(SCHEDULES_TABLE).select("id,equipment_info").eq("recurrence_type", "weekly").execute()
    have = {r.get("equipment_info") for r in (getattr(rows, "data", rows) or [])}
    metered = supabase_client.table(COMPRESSORS_TABLE).select("equipment_id,status").execute()
    offline = {r.get("equipment_id") for r in (getattr(metered, "data", metered) or []) if r.get("status") == "offline"}

    created, skipped = [], []
    for unit in units:
        marker = routine_marker(unit["id"])
        if marker in have or unit["id"] in offline:
            skipped.append(unit["id"])
            continue
        name = fields_from_register(unit)["name"]
        body = {
            "name": f"Weekly routine — {name}",
            "equipment_info": marker,
            "to_department": "Engineering",
            "recurrence_type": "weekly",
            "recurrence_dow": 1,
            "priority": "medium",
            "active": True,
            "next_due_date": _next_monday(today).isoformat(),
            "job_request_details": f"Routine weekly maintenance for {name} ({unit.get('location') or 'see register'}).",
            "job_instructions": "Check oil level and top up, drain condensate, inspect belts, filters and hoses for wear and leaks, record running hours.",
        }
        # M1: the register link alongside the marker (the marker stays: the
        # ensure matches on it, and M0 relies on that. Dropped pre-SQL).
        if has_columns(supabase_client, SCHEDULES_TABLE, ("equipment_id", "classification")):
            body["equipment_id"] = unit["id"]
            body["classification"] = "planned_maintenance"
        inserted = supabase_client.table(SCHEDULES_TABLE).insert(body).execute()
        data = getattr(inserted, "data", inserted) or []
        created.append({"equipment_id": unit["id"], "schedule_id": data[0].get("id") if data else None})
    return {"checked": len(units), "created": created, "skipped": skipped}


@router.post("/routine-schedules/ensure")
async def ensure_routine_schedules_endpoint(
    supabase_client = Depends(get_supabase),
    current_user: dict = Depends(require_role('manager')),
):
    """Create the missing weekly routine schedules for the register's compressors.

    The same ensure also runs inside schedule generation, so this endpoint is the manual
    trigger (and shows what it did) rather than something anyone must remember to call.
    """
    try:
        return {"success": True, **ensure_weekly_routine_schedules(supabase_client)}
    except Exception as e:
        logger.error(f"Error ensuring routine schedules: {str(e)}")
        raise server_error(e, "Preparing routine schedules")


# Function to initialize data on startup
async def on_startup():
    """Initialize compressors data on startup"""
    try:
        supabase_client = get_supabase()
        # No mock data - system starts clean
        logger.info("Compressors system ready - starting with clean database")
    except Exception as e:
        logger.error(f"Error during compressors startup: {e}")