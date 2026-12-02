from fastapi import APIRouter, HTTPException, Query, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from datetime import datetime, date
from app.supabase_client import supabase, one_row
from app.auth import get_current_user, get_current_user_optional, require_role
from app.aggregation import count_by
from app.db_helpers import apply_date_range, fetch_all_pages, get_or_404
from app.serialization import encode_json_fields, decode_json_fields
from app.errors import server_error
from app.concurrency import assert_unchanged, CHANGED_MESSAGE
from app.scope import apply_list_scope, assert_row_visible, filter_rows, person_ids_for, stamp_create, viewer_scope
import logging

logger = logging.getLogger(__name__)
router = APIRouter()

# Pydantic Models matching frontend exactly
class TimesheetEntryCreate(BaseModel):
    employee_id: int
    date: date
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    regular_hours: float = 0
    overtime_hours: float = 0
    holiday_overtime_hours: float = 0
    nightshift_hours: float = 0
    standby_allowance: bool = False
    nightshift_allowance: bool = False
    total_hours: float = 0
    status: str = "work"
    notes: Optional[str] = None
    overtime_periods: Optional[List[Dict[str, Any]]] = []
    callout_overtime_hours: float = 0
    callout_count: int = 0

# Columns the server stamps on every write — never part of the "is this the
# same base?" comparison for create-if-absent.
_GENERATED_COLUMNS = frozenset({"id", "created_at", "updated_at"})


def _comparable_base(row: Dict[str, Any]) -> Dict[str, Any]:
    """The request-meaningful content of a timesheet row: everything except the
    server-stamped columns, with the JSON-encoded `overtime_periods` decoded so
    a stored row and a fresh payload compare as values, not strings."""
    base = {k: v for k, v in row.items() if k not in _GENERATED_COLUMNS}
    if isinstance(base.get("overtime_periods"), str):
        try:
            base["overtime_periods"] = decode_json_fields({"overtime_periods": base["overtime_periods"]}, ['overtime_periods'])["overtime_periods"]
        except Exception:
            pass
    return base


def _same_base(existing_row: Dict[str, Any], new_payload: Dict[str, Any]) -> bool:
    """True when the new payload carries exactly the base already saved for this
    employee/day — an identical repeat (e.g. a client retry after a lost
    response), safe to replay without writing. Any difference means someone
    saved a different base first, which must conflict, never silently
    overwrite (N04)."""
    comparable = _comparable_base(new_payload)
    current = _comparable_base(existing_row)
    return all(k in current and current[k] == v for k, v in comparable.items()) and \
        all(k in comparable and comparable[k] == v for k, v in current.items())


class TimesheetEntryUpdate(BaseModel):
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    regular_hours: Optional[float] = None
    overtime_hours: Optional[float] = None
    holiday_overtime_hours: Optional[float] = None
    nightshift_hours: Optional[float] = None
    standby_allowance: Optional[bool] = None
    nightshift_allowance: Optional[bool] = None
    total_hours: Optional[float] = None
    status: Optional[str] = None
    notes: Optional[str] = None
    overtime_periods: Optional[List[Dict[str, Any]]] = None
    callout_overtime_hours: Optional[float] = None
    callout_count: Optional[int] = None
    # The updated_at the edit form was opened with; a save is refused if the record has changed since (app/concurrency.py).
    expected_updated_at: Optional[str] = None

# Timesheet Endpoints
@router.get("")
async def get_timesheets(
    employee_id: Optional[int] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get timesheet entries with optional filters"""
    person_ids = person_ids_for(supabase, current_user)
    try:
        def _base_query():
            q = supabase.table("timesheets").select("*")
            if employee_id:
                q = q.eq("employee_id", employee_id)
            q = apply_list_scope(q, current_user, "timesheets", supabase, person_ids)
            q = apply_date_range(
                q, "date",
                start_date.isoformat() if start_date else None,
                end_date.isoformat() if end_date else None,
            )
            # Stable ascending order so pagination is deterministic (date desc + no range
            # dropped the oldest days once the period exceeded PostgREST's 1000-row cap).
            return q.order("date", desc=False).order("id", desc=False)

        def _page(start: int, end: int):
            return _base_query().range(start, end).execute()

        return fetch_all_pages(_page)
        
    except Exception as e:
        logger.error(f"Error fetching timesheets: {str(e)}")
        raise server_error(e, "Loading timesheets")

@router.post("")
async def create_timesheet_entry(entry: TimesheetEntryCreate, current_user: dict = Depends(get_current_user)):
    """Create a new timesheet entry"""
    if viewer_scope(current_user) is not None:
        stamp_create(current_user, "timesheets", {"employee_id": entry.employee_id},
                     supabase, person_ids_for(supabase, current_user))
    try:
        logger.info(f"Creating timesheet entry for employee {entry.employee_id} on {entry.date}")
        
        # Convert to dict
        data_to_insert = entry.model_dump()
        data_to_insert['date'] = data_to_insert['date'].isoformat()
        
        # Handle JSON fields
        data_to_insert = encode_json_fields(data_to_insert, ['overtime_periods'])
        
        # Add timestamps
        now = datetime.utcnow().isoformat()
        data_to_insert["created_at"] = now
        data_to_insert["updated_at"] = now
        
        # Check for existing entry
        existing = supabase.table("timesheets").select("*").eq(
            "employee_id", entry.employee_id
        ).eq("date", data_to_insert["date"]).execute()
        existing_row = one_row(existing)

        if existing_row:
            # Create-if-absent (N04): the row for this employee/day already
            # exists. An identical repeat replays the saved row with no write,
            # so a client retry after a lost response can never duplicate or
            # silently overwrite; a different base on the same row is a 409
            # carrying the current row for reconciliation.
            if _same_base(existing_row, data_to_insert):
                logger.info(
                    f"Duplicate POST for employee {entry.employee_id} on "
                    f"{data_to_insert['date']}: replaying row {existing_row['id']} without writing"
                )
                return {"action": "duplicate", "data": decode_json_fields(existing_row, ['overtime_periods'])}
            logger.warning(
                f"Conflicting POST for employee {entry.employee_id} on "
                f"{data_to_insert['date']}: row {existing_row['id']} already holds a different base"
            )
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "A timesheet entry for this employee and day already exists with different values. Reload it to see the saved values, then save again if yours should win.",
                    "current": decode_json_fields(existing_row, ['overtime_periods']),
                },
            )
        else:
            # Create new
            response = supabase.table("timesheets").insert(data_to_insert).execute()
            action = "created"
            logger.info(f"Created new timesheet entry")

        created_or_updated = one_row(response)
        if created_or_updated:
            result = decode_json_fields(created_or_updated, ['overtime_periods'])
            return {"action": action, "data": result}
        else:
            raise HTTPException(status_code=500, detail="Database operation failed")
            
    except Exception as e:
        logger.error(f"Error creating timesheet entry: {str(e)}")
        raise server_error(e, "Creating timesheet entry")

@router.get("/{entry_id}")
async def get_timesheet_entry(entry_id: int, current_user: dict = Depends(get_current_user)):
    """Get a specific timesheet entry by ID"""
    try:
        result = get_or_404(supabase, "timesheets", entry_id, detail="Timesheet entry not found")
        assert_row_visible(current_user, "timesheets", result, supabase,
                           person_ids_for(supabase, current_user), detail="Timesheet entry not found")
        return decode_json_fields(result, ['overtime_periods'])


    except Exception as e:
        logger.error(f"Error fetching timesheet entry: {str(e)}")
        raise server_error(e, "Loading timesheet entry")

@router.patch("/{entry_id}")
async def update_timesheet_entry(entry_id: int, updated: TimesheetEntryUpdate, current_user: dict = Depends(get_current_user)):
    """Update a timesheet entry"""
    try:
        # Check if entry exists
        existing = get_or_404(supabase, "timesheets", entry_id, detail="Timesheet entry not found")
        if viewer_scope(current_user) is not None:
            assert_row_visible(current_user, "timesheets", existing, supabase,
                               person_ids_for(supabase, current_user), detail="Timesheet entry not found")

        # exclude_unset, not a None-filter: an explicitly-sent null must clear the
        # field, not be silently dropped. See work_orders (backend edec24a).
        data_to_update = updated.model_dump(exclude_unset=True)
        expected = data_to_update.pop('expected_updated_at', None)
        assert_unchanged(existing, expected)

        # Handle JSON fields — only if the caller actually sent this field, matching
        # exclude_unset above (encode_json_fields would otherwise add it fresh).
        if 'overtime_periods' in data_to_update:
            data_to_update = encode_json_fields(data_to_update, ['overtime_periods'])

        data_to_update["updated_at"] = datetime.utcnow().isoformat()

        # Atomic version-qualified write (N04): the version the caller opened
        # rides in the write filter, so a change landing between our read and
        # this write matches zero rows instead of silently overwriting.
        write_query = supabase.table("timesheets").update(data_to_update).eq("id", entry_id)
        if expected not in (None, "") and existing.get("updated_at") not in (None, ""):
            write_query = write_query.eq("updated_at", existing["updated_at"])
        response = write_query.execute()
        updated_row = one_row(response)

        if updated_row:
            return decode_json_fields(updated_row, ['overtime_periods'])

        # Zero rows matched: re-read once to tell a concurrent change (409)
        # from a concurrent delete (404) instead of guessing.
        reread = supabase.table("timesheets").select("*").eq("id", entry_id).execute()
        if not one_row(reread):
            raise HTTPException(status_code=404, detail="Timesheet entry not found")
        raise HTTPException(status_code=409, detail=CHANGED_MESSAGE)
            
    except Exception as e:
        logger.error(f"Error updating timesheet entry: {str(e)}")
        raise server_error(e, "Updating timesheet entry")

@router.delete("/{entry_id}")
async def delete_timesheet_entry(entry_id: int, current_user: dict = Depends(require_role('manager'))):
    """Delete a timesheet entry"""
    try:
        # Check if entry exists
        existing = get_or_404(supabase, "timesheets", entry_id, detail="Timesheet entry not found")
        if viewer_scope(current_user) is not None:
            assert_row_visible(current_user, "timesheets", existing, supabase,
                               person_ids_for(supabase, current_user), detail="Timesheet entry not found")

        supabase.table("timesheets").delete().eq("id", entry_id).execute()
        
        logger.info(f"Deleted timesheet entry ID: {entry_id}")
        return {"success": True, "message": "Timesheet entry deleted successfully"}
        
    except Exception as e:
        logger.error(f"Error deleting timesheet entry: {str(e)}")
        raise server_error(e, "Deleting timesheet entry")

# Statistics endpoint
@router.get("/stats/summary")  # deliberately open — aggregate counts, not individual records
async def get_timesheet_stats(
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    current_user: Optional[dict] = Depends(get_current_user_optional),
):
    """Get summary statistics for timesheets.

    Open as before; a signed-in scoped viewer counts their people only."""
    try:
        def _base_query():
            q = supabase.table("timesheets").select("*")
            return apply_date_range(
                q, "date",
                start_date.isoformat() if start_date else None,
                end_date.isoformat() if end_date else None,
            ).order("date", desc=False).order("id", desc=False)

        records = fetch_all_pages(lambda s, e: _base_query().range(s, e).execute())
        records = filter_rows(current_user, "timesheets", records, supabase,
                              person_ids_for(supabase, current_user))
        
        # Simple calculations
        total_entries = len(records)
        total_regular = sum(r.get('regular_hours', 0) for r in records)
        total_overtime = sum(r.get('overtime_hours', 0) for r in records)
        total_holiday = sum(r.get('holiday_overtime_hours', 0) for r in records)
        total_nightshift = sum(r.get('nightshift_hours', 0) for r in records)
        total_hours = sum(r.get('total_hours', 0) for r in records)
        
        # Count by status
        status_counts = count_by(records, 'status')
        
        # Get unique employees
        employee_ids = set(record['employee_id'] for record in records if 'employee_id' in record)
        
        # Get days with entries
        unique_dates = set(record['date'] for record in records if 'date' in record)
        
        # Count standby days
        standby_days = sum(1 for record in records if record.get('standby_allowance', False))
        
        return {
            "total_entries": total_entries,
            "total_employees": len(employee_ids),
            "total_days": len(unique_dates),
            "total_hours": {
                "regular": total_regular,
                "overtime": total_overtime,
                "holiday_overtime": total_holiday,
                "nightshift": total_nightshift,
                "total": total_hours
            },
            "status_breakdown": status_counts,
            "standby_days": standby_days,
            "average_hours_per_day": total_hours / len(unique_dates) if unique_dates else 0,
            "average_hours_per_employee": total_hours / len(employee_ids) if employee_ids else 0
        }
        
    except Exception as e:
        logger.error(f"Error fetching timesheet stats: {str(e)}")
        raise server_error(e, "Loading timesheet stats")
