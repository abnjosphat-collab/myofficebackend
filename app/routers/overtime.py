from fastapi import APIRouter, HTTPException, Header, Depends, Query
from starlette.concurrency import run_in_threadpool
import httpx
from pydantic import BaseModel, Field, validator
from typing import Annotated, Optional, List, Dict, Any, cast
from app.shared_cache import REGISTER_TTL, shared_cached
from app.supabase_client import supabase, rows
from app.auth import get_current_user, require_role
from app.clock import now_harare
from app.overtime_conflicts import INACTIVE_STATUSES, conflict_message, find_conflict, future_time_message, neighbour_dates, time_window
from app.audit import decision_stamp, has_columns
from app.leave_conflicts import conflict_message as leave_conflict_message, overlapping_leave
from app.signature_levels import SIG_COLUMNS, can_sign, check_level_eligible, check_reject_eligible, level_fields, next_level, resolve_designation
from app.concurrency import assert_unchanged, touch
from app.db_helpers import get_or_404
from app.scope import apply_list_scope, assert_row_visible, employee_number_on_register, person_ids_for, row_visible, stamp_create, viewer_scope
from app.serialization import encode_json_fields, decode_json_fields
from app.errors import server_error
import logging
import threading
from datetime import date, datetime
import re

_CLOCK_TIME = re.compile(r'^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$')

logger = logging.getLogger(__name__)
router = APIRouter()

class OvertimeCreate(BaseModel):
    employee_name: str = Field(..., min_length=1)
    employee_id: Optional[str] = None
    employee_db_id: Optional[int] = Field(default=None, gt=0)
    position: str = Field(..., min_length=1)
    # Was silently dropped on every save before this — the form has always sent it
    # (autofilled from the employee picker), but this model never declared the field,
    # so every existing record ended up with no department at all ("Unassigned" in the
    # By Section breakdown regardless of who actually worked it).
    department: Optional[str] = None
    # Accounting destination for this overtime. This is deliberately separate from
    # department, which remains the employee's home department.
    cost_centre: str = "Engineering"
    overtime_type: str
    # 'planned' / 'unplanned' / None (unclassified) — the frontend owns the enum,
    # same loose-typing convention as overtime_type/status in this router.
    planning_status: Optional[str] = None
    # 'cash' (will be paid) / 'lieu' (compensated with time off instead of pay) /
    # None (unclassified). Named payout_method, not payment_status, so its 'cash'
    # value can't be confused with OTStatus's own unrelated 'paid' value (the
    # approval-lifecycle status, pending->approved->paid). No hard link to a
    # specific Leave-in-Lieu request — just a manual flag set by whoever
    # reconciles it.
    payout_method: Optional[str] = None
    date: str
    # Reason/contact/exact times are no longer mandatory — a fast path for when someone is
    # pressed for time: either give start_time+end_time (hours computed from them) OR just
    # `hours` directly. validate_has_duration below requires one or the other.
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    hours: Optional[float] = Field(None, gt=0, le=24)
    reason: Optional[str] = None
    contact_number: Optional[str] = None
    emergency_contact: Optional[str] = None
    # Same bug class as department above: the form has always sent notes, but the
    # model never declared it, so Pydantic dropped it on every save.
    notes: Optional[str] = None
    # Reference/cost log only — same scope as breakdowns.spares_used and
    # work_orders.spares_used, neither of which touches Spares-module stock
    # (current_quantity stays a Stores-department function, per explicit product
    # decision). unit_price is whatever the Spares register listed at pick time.
    spares_used: Optional[List[Dict[str, Any]]] = None

    @validator("employee_db_id", always=True)
    def validate_employee_reference(cls, value, values):
        if value is None and not (values.get("employee_id") or "").strip():
            raise ValueError("Pick an employee or enter their mine number.")
        return value

    @validator('hours', always=True)
    def validate_has_duration(cls, v, values):
        if v is None and not (values.get('start_time') and values.get('end_time')):
            raise ValueError('Provide either start_time and end_time, or hours directly.')
        return v

    @validator('cost_centre')
    def normalize_cost_centre(cls, v):
        return (v or '').strip() or 'Engineering'

class BulkCreatePerson(BaseModel):
    # One person's identity + own details in a bulk save. `ref` is the client's
    # echo key so outcomes map back without trusting names. Position is checked
    # per person by the worker (an empty one fails only that person), so it
    # carries no min_length here.
    ref: Optional[str] = None
    employee_name: str = Field(..., min_length=1)
    employee_id: Optional[str] = None
    employee_db_id: Optional[int] = Field(default=None, gt=0)
    position: str = ""
    department: Optional[str] = None
    contact_number: Optional[str] = None
    emergency_contact: Optional[str] = None


class BulkCreateRequest(BaseModel):
    # Shared shift for the whole crew, saved with per-person reconciliation:
    # missing valid requests are created, matching existing ones are reported
    # already saved untouched, genuine conflicts come back for review. The
    # single-create contract above is unchanged.
    date: str
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    hours: Optional[float] = Field(None, gt=0, le=24)
    overtime_type: str
    planning_status: Optional[str] = None
    payout_method: Optional[str] = None
    cost_centre: str = "Engineering"
    reason: Optional[str] = None
    notes: Optional[str] = None
    spares_used: Optional[List[Dict[str, Any]]] = None
    people: List[BulkCreatePerson] = Field(..., min_length=1)

    @validator('cost_centre')
    def normalize_cost_centre(cls, v):
        return (v or '').strip() or 'Engineering'


class BulkCreateOutcomeOut(BaseModel):
    ref: str
    employee_name: str
    outcome: str  # saved | already_saved | needs_review | failed | uncertain
    record: Optional[Dict[str, Any]] = None
    existing: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None


class BulkCreateResponseOut(BaseModel):
    outcomes: List[BulkCreateOutcomeOut]
    counts: Dict[str, int]


class BulkStatusUpdate(BaseModel):
    # Who approved or rejected, and when, is stamped by the server from the signed-in session: the browser may send
    # the drawn signature, never an approver name or a time (tests/test_data_integrity_rules.py enforces this).
    ids: List[int] = Field(..., min_length=1)
    status: str
    approval_signature: Optional[str] = None

    @validator('status')
    def status_must_be_approval(cls, v):
        if v not in ('approved', 'rejected'):
            raise ValueError('status must be approved or rejected')
        return v


class BulkStatusResponse(BaseModel):
    succeeded: int
    failed: int
    updated: List[Dict[str, Any]]

class BulkEditUpdate(BaseModel):
    # Bulk field edit. Identity fields (employee_*, position, department),
    # spares and every lifecycle field are deliberately absent: bulk-overwriting
    # who worked the hours, or flipping approval state without the signature
    # gate, is never a bulk operation. Times travel as a pair (a crew's shift
    # moved together); the endpoint clears any directly-entered hours so the new
    # times drive them, as a single edit does. extra='forbid' so a mistyped
    # field 422s loudly instead of silently editing nothing.
    class Config:
        extra = 'forbid'

    ids: List[int] = Field(..., min_length=1)
    date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    overtime_type: Optional[str] = None
    planning_status: Optional[str] = None
    payout_method: Optional[str] = None
    cost_centre: Optional[str] = None
    reason: Optional[str] = None
    notes: Optional[str] = None

    @validator('start_time', 'end_time')
    def validate_clock_time(cls, v):
        if v is not None and not _CLOCK_TIME.match(v):
            raise ValueError('Times must be HH:MM, for example 17:30.')
        return v

    @validator('end_time', always=True)
    def validate_time_pair(cls, v, values):
        start = values.get('start_time')
        if (start is None) != (v is None):
            raise ValueError('Give both a start and an end time.')
        if start is not None and start[:5] == v[:5]:
            raise ValueError('The start and end time are the same, so no hours were worked.')
        return v


class BulkEditResponse(BaseModel):
    succeeded: int
    failed: int
    errors: List[str] = []
    updated: List[Dict[str, Any]]


class TakeAsLeaveInput(BaseModel):
    # The days the lieu leave was actually taken on (not the OT date).
    start_date: date
    end_date: date


# After approval/payment/rejection, business-field edits must not bypass workflow (F03).
_OT_LOCKED_STATUSES = frozenset({"approved", "paid", "rejected"})


class OvertimeUpdate(BaseModel):
    employee_name: Optional[str] = None
    employee_id: Optional[str] = None
    position: Optional[str] = None
    department: Optional[str] = None
    cost_centre: Optional[str] = None
    overtime_type: Optional[str] = None
    planning_status: Optional[str] = None
    payout_method: Optional[str] = None
    date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    hours: Optional[float] = Field(None, gt=0, le=24)
    reason: Optional[str] = None
    contact_number: Optional[str] = None
    emergency_contact: Optional[str] = None
    notes: Optional[str] = None
    spares_used: Optional[List[Dict[str, Any]]] = None
    status: Optional[str] = None
    approval_signature: Optional[str] = None
    # The updated_at the edit form was opened with; a save is refused if the record has changed since (app/concurrency.py).
    expected_updated_at: Optional[str] = None

    @validator('cost_centre')
    def normalize_cost_centre(cls, v):
        return (v or '').strip() or 'Engineering'

# GET all overtime
@router.get("")
@router.get("/")
@shared_cached("overtime", REGISTER_TTL)
async def get_overtime(
    status: Optional[str] = None, overtime_type: Optional[str] = None,
    employee_id: Optional[str] = None, current_user: dict = Depends(get_current_user),
    start_date: Optional[date] = None, end_date: Optional[date] = None,
    limit: Annotated[Optional[int], Query(ge=1, le=200)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Overtime within the optional inclusive shift-date range, with optional pagination."""
    if start_date and end_date and start_date > end_date:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    return await run_in_threadpool(
        _get_overtime, status, overtime_type, employee_id, current_user, start_date, end_date,
        limit, offset,
    )


# Signature images are detail-only: excluding them in SQL also saves database
# egress, rather than downloading every image and stripping it in Python.
_LIST_COLUMNS = (
    "id,employee_name,employee_id,position,department,cost_centre,overtime_type,"
    "planning_status,payout_method,date,start_time,end_time,hours,reason,"
    "contact_number,emergency_contact,notes,spares_used,status,applied_date,"
    "created_at,updated_at"
)


def _employee_link_available() -> bool:
    return has_columns(supabase, "overtime", ("employee_db_id",))


def _levels_enabled() -> bool:
    """Whether the signature-level columns exist yet (legacy single-step signing until they do)."""
    return has_columns(supabase, "overtime", SIG_COLUMNS)


def _link_columns(columns: str) -> str:
    return columns + ",employee_db_id" if _employee_link_available() else columns


def _overtime_row(row: dict) -> dict:
    # Keep the API mine-number field a string even though numberless records
    # store SQL NULL so the legacy mine-number foreign key still applies.
    decoded = decode_json_fields(row, ["spares_used"])
    if "employee_id" in decoded and decoded["employee_id"] is None:
        decoded["employee_id"] = ""
    return decoded


def _get_overtime(status, overtime_type, employee_id, current_user, start_date, end_date, limit, offset):
    """Read scope and all pages in a worker, without large signature images."""
    person_ids = person_ids_for(supabase, current_user)
    try:
        logger.info("Fetching overtime data...")
        decisions = ("approved_by", "approved_at", "rejected_by", "rejected_at")
        linked = _employee_link_available()
        columns = _LIST_COLUMNS + (",employee_db_id" if linked else "")
        if has_columns(supabase, "overtime", decisions):
            columns += "," + ",".join(decisions)
        # Signature level stamps ride along in lists (names/times only — the
        # drawn signature images stay detail-only, as approval_signature does).
        sig_stamps = tuple(c for c in SIG_COLUMNS if not c.endswith("_signature"))
        if has_columns(supabase, "overtime", sig_stamps):
            columns += "," + ",".join(sig_stamps)

        def _build_query():
            q = supabase.table("overtime").select(columns)
            if status:
                q = q.eq("status", status)
            if overtime_type:
                q = q.eq("overtime_type", overtime_type)
            if employee_id:
                q = q.eq("employee_id", employee_id)
            if start_date:
                q = q.gte("date", start_date.isoformat())
            if end_date:
                q = q.lte("date", end_date.isoformat())
            q = apply_list_scope(q, current_user, "overtime", supabase, person_ids, legacy_link_only=not linked)
            return q.order("created_at", desc=True).order("id", desc=True)

        # Supabase PostgREST caps each request at 1000 rows — a single unbounded
        # .execute() here silently returned only the 1000 most-recently-created
        # records once the table grew past that, with older ones invisible to the
        # frontend (list view, Weekly Summary, analysis) even though they were
        # still safely in the database. Loop with .range() until exhausted, same
        # pattern as spares.py's list endpoint.
        def _fetch_pages():
            PAGE = 1000
            data: list = []
            start = 0
            while True:
                batch = (_build_query().range(start, start + PAGE - 1).execute().data or [])
                data.extend(batch)
                if len(batch) < PAGE:
                    return data
                start += PAGE

        # supabase-py uses blocking HTTP. A large register spans multiple pages;
        # keep those calls from stalling other requests on the async event loop.
        data = (
            (_build_query().range(offset, offset + limit - 1).execute().data or [])
            if limit is not None else _fetch_pages()
        )

        # The list is the whole register on a slow link: leave each row's drawn approval signature (a data-URL image) out of it. Nothing on the list reads it back, and the single-record read below keeps the full row.
        logger.info(f"Returning {len(data)} records")
        return [_overtime_row({k: v for k, v in record.items() if k != 'approval_signature'}) for record in data]

    except httpx.TransportError as e:
        raise server_error(e, "Loading overtime", status_code=503)
    except Exception as e:
        logger.error(f"Error fetching overtime: {str(e)}")
        raise server_error(e, "Loading overtime")


# ---------- GET overtime by id (deep-link fetch for the notifications bell) ----------
@router.get("/{overtime_id}")
async def get_overtime_by_id(overtime_id: int, current_user: dict = Depends(get_current_user)):
    return await run_in_threadpool(_get_overtime_by_id, overtime_id, current_user)


def _get_overtime_by_id(overtime_id: int, current_user: dict):
    """Load a scoped detail without blocking other requests."""
    try:
        row = get_or_404(supabase, "overtime", overtime_id, detail="Overtime not found")
        assert_row_visible(current_user, "overtime", row, supabase,
                           person_ids_for(supabase, current_user), detail="Overtime not found")
        return _overtime_row(row)
    except Exception as e:
        logger.error(f"Error fetching overtime {overtime_id}: {str(e)}")
        raise server_error(e, "Loading overtime")


def _future_refusal(day: object, start: object, end: object) -> Optional[str]:
    """Why this work date/time cannot be saved yet, on the site clock (Africa/Harare), or None when it has been reached."""
    return future_time_message(day, start, end, now_harare())


def _overlapping_request(employee_id: Optional[str], day: Optional[str], start: Optional[str], end: Optional[str], ignore_id: Any = None, *, employee_db_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Another live request of this person whose time overlaps the window, or None (also None when there is no window to compare)."""
    if not ((employee_id or employee_db_id) and day and start and end):
        return None
    dates = neighbour_dates(day)
    if not dates:
        return None
    query = supabase.table("overtime").select("id,employee_name,date,start_time,end_time,status")
    query = query.eq("employee_id", employee_id) if employee_id else query.eq("employee_db_id", employee_db_id)
    response = query.in_("date", dates).execute()
    return find_conflict(rows(response), day, start, end, ignore_id)


# POST create overtime
@router.post("")
@router.post("/")
async def create_overtime(overtime: OvertimeCreate, current_user: dict = Depends(get_current_user)):
    """Keep blocking Supabase scope, conflict, insert and audit work off the event loop."""
    return await run_in_threadpool(_create_overtime, overtime, current_user)


def _resolve_person_link(employee_id, employee_db_id, employee_name, current_user):
    """Authoritative identity for a save: scope-stamp first (as the single
    create always has), then resolve a register id to its mine number and
    register name. Raises HTTPException for an unusable reference."""
    person_link: dict[str, Any] = {"employee_id": employee_id}
    if viewer_scope(current_user) is not None:
        if employee_db_id is not None:
            person_link["employee_db_id"] = employee_db_id
        stamp_create(current_user, "overtime", person_link, supabase, person_ids_for(supabase, current_user))
    if employee_db_id is not None:
        if not _employee_link_available():
            raise HTTPException(503, detail="Saving overtime without a mine number is temporarily unavailable.")
        employees = rows(supabase.table("employees").select("id,employee_id,first_name,last_name,archived")
                         .eq("id", employee_db_id).limit(1).execute())
        if not employees or employees[0].get("archived"):
            raise HTTPException(422, detail="Pick an active employee from the employee register.")
        mine_number = employees[0].get("employee_id") or None
        if employee_id and employee_id != mine_number:
            raise HTTPException(422, detail="The mine number does not belong to the selected employee.")
        person = employees[0]
        person_link = {"employee_id": mine_number, "employee_db_id": person["id"]}
        employee_name = " ".join(f"{person.get('first_name') or ''} {person.get('last_name') or ''}".split()) or employee_name
    return person_link, employee_name


def _create_overtime(overtime: OvertimeCreate, current_user: dict):
    """Perform one save, preserving actor context and never replaying an uncertain write."""
    attempted_insert = None
    try:
        person_link, employee_name = _resolve_person_link(
            overtime.employee_id, overtime.employee_db_id, overtime.employee_name, current_user)
        logger.info(f"Creating overtime for: {overtime.employee_name}")

        # Overtime can only be recorded for time already reached on the site clock; the browser mirrors this, the server decides.
        future = _future_refusal(overtime.date, overtime.start_time, overtime.end_time)
        if future:
            raise HTTPException(status_code=422, detail=future)

        # The browser only warns; this is the check that holds when a second laptop or a stale page submits the same time again.
        clash = _overlapping_request(person_link["employee_id"], overtime.date, overtime.start_time, overtime.end_time,
                                     employee_db_id=person_link.get("employee_db_id"))
        if clash:
            raise HTTPException(status_code=409, detail=conflict_message(clash))

        data_to_insert = {
            "employee_name": employee_name,
            **person_link,
            "position": overtime.position,
            "department": overtime.department,
            "cost_centre": overtime.cost_centre,
            "overtime_type": overtime.overtime_type,
            "planning_status": overtime.planning_status,
            "payout_method": overtime.payout_method,
            "date": overtime.date,
            "start_time": overtime.start_time,
            "end_time": overtime.end_time,
            "hours": overtime.hours,
            "reason": overtime.reason,
            "contact_number": overtime.contact_number,
            "emergency_contact": overtime.emergency_contact,
            "notes": overtime.notes,
            "spares_used": overtime.spares_used or [],
            "status": "pending",
            "applied_date": datetime.utcnow().isoformat()
        }
        data_to_insert = encode_json_fields(data_to_insert, ['spares_used'])

        # Never log employee/contact/reason payloads or returned signatures.
        insert_query = supabase.table("overtime").insert(data_to_insert)
        attempted_insert = data_to_insert
        response = insert_query.execute()


        if hasattr(response, 'data') and response.data:
            created_data = _overtime_row(rows(response)[0])
            logger.info(f"Successfully created overtime with ID: {created_data.get('id')}")
            return created_data
        else:
            logger.error("No data returned from Supabase")
            raise server_error(RuntimeError("Supabase returned no row for the insert"), "Creating overtime")

    except HTTPException:
        raise
    except httpx.TransportError as e:
        # The request may have committed before its response was lost. The
        # server-generated application timestamp identifies THIS attempt; do
        # not replay INSERT or adopt an arbitrary same-person/day record.
        recovered = _committed_overtime(attempted_insert)
        if recovered is not None:
            return recovered
        raise server_error(e, "Creating overtime", status_code=503)
    except Exception as e:
        logger.error(f"Error creating overtime: {str(e)}")
        raise server_error(e, "Creating overtime")


def _committed_overtime(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Reconcile one uncertain insert using its server-generated timestamp."""
    if payload is None:
        return None
    try:
        identity_column = "employee_db_id" if payload.get("employee_db_id") else "employee_id"
        response = (supabase.table("overtime").select("*")
                    .eq(identity_column, payload[identity_column])
                    .eq("date", payload["date"])
                    .eq("applied_date", payload["applied_date"])
                    .limit(2).execute())
        found = rows(response)
        if len(found) == 1:
            return _overtime_row(found[0])
    except Exception:
        logger.warning("Could not reconcile the uncertain overtime insert", exc_info=True)
    return None

# ---------- POST bulk create with reconciliation ----------
# One submit for a whole crew: save only the missing valid requests, report
# matching existing ones as already saved (untouched), and keep genuine
# conflicts for review. The server decides from current records; the
# browser's loaded list is advisory only. See DESIGN.md beside the brief.

_BULK_CREATE_LOCK = threading.Lock()


def _norm_reason(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _effective_hours(hours_value, window):
    if hours_value is not None:
        try:
            return float(hours_value)
        except (TypeError, ValueError):
            return None
    if window is not None:
        return (window[1] - window[0]) / 60.0
    return None


def _materials_match(existing, existing_window, overtime_type, cost_centre, planning_status,
                     payout_method, reason, submitted_hours, submitted_window) -> bool:
    """Whether an existing timed request means the same shift as the submission:
    same window (checked by the caller) plus the same meaningful details."""
    if str(existing.get("overtime_type") or "").strip() != str(overtime_type or "").strip():
        return False
    if (str(existing.get("cost_centre") or "").strip() or "Engineering") != (str(cost_centre or "").strip() or "Engineering"):
        return False
    if (existing.get("planning_status") or None) != (planning_status or None):
        return False
    if (existing.get("payout_method") or None) != (payout_method or None):
        return False
    if _norm_reason(existing.get("reason")) != _norm_reason(reason):
        return False
    theirs = _effective_hours(existing.get("hours"), existing_window)
    mine = _effective_hours(submitted_hours, submitted_window)
    return theirs is not None and mine is not None and abs(theirs - mine) < 1e-9


def _existing_summary(row) -> Dict[str, Any]:
    return {
        "id": row.get("id"), "employee_name": row.get("employee_name"), "date": row.get("date"),
        "start_time": row.get("start_time"), "end_time": row.get("end_time"),
        "hours": row.get("hours"), "status": row.get("status"),
        "overtime_type": row.get("overtime_type"),
    }


def _bulk_outcome(ref, name, outcome, record=None, existing=None, reason=None):
    return {"ref": ref, "employee_name": name, "outcome": outcome,
            "record": record, "existing": existing, "reason": reason}


def _bulk_candidates(person_link, dates):
    """This person's requests on the given dates, by either identity column.
    Two narrow queries (never the whole register), merged by id."""
    cols = _link_columns(
        "id,employee_name,date,start_time,end_time,hours,status,overtime_type,"
        "cost_centre,planning_status,payout_method,reason,applied_date")
    found: Dict[Any, Dict[str, Any]] = {}
    queries = []
    if person_link.get("employee_db_id") is not None and _employee_link_available():
        queries.append(("employee_db_id", person_link["employee_db_id"]))
    if person_link.get("employee_id"):
        queries.append(("employee_id", person_link["employee_id"]))
    for col, val in queries:
        for row in rows(supabase.table("overtime").select(cols).eq(col, val).in_("date", dates).execute()):
            found[row.get("id")] = row
    return list(found.values())


@router.post("/bulk-create", response_model=BulkCreateResponseOut)
async def bulk_create_overtime(body: BulkCreateRequest, current_user: dict = Depends(get_current_user)):
    """Reconcile and save a crew's overtime in one request (see _bulk_create_overtime)."""
    return await run_in_threadpool(_bulk_create_overtime, body, current_user)


def _bulk_create_overtime(body: BulkCreateRequest, current_user: dict):
    # Shared shape first: a batch-wide problem refuses before any write.
    try:
        day = date.fromisoformat(str(body.date)[:10])
    except ValueError:
        raise HTTPException(422, detail="Give a valid work date.")
    start, end = body.start_time, body.end_time
    if bool(start) != bool(end):
        raise HTTPException(422, detail="Give both a start and an end time.")
    if start and str(start)[:5] == str(end)[:5]:
        raise HTTPException(422, detail="The start and end time are the same, so no hours were worked.")
    timed = bool(start and end)
    if not timed and body.hours is None:
        raise HTTPException(422, detail="Provide either start_time and end_time, or hours directly.")
    future = _future_refusal(body.date, start if timed else None, end if timed else None)
    if future:
        raise HTTPException(422, detail=future)
    person_ids = person_ids_for(supabase, current_user) if viewer_scope(current_user) is not None else None
    outcomes = [
        _bulk_create_person(body, person, index, current_user, person_ids, timed, day)
        for index, person in enumerate(body.people)
    ]
    counts = {"saved": 0, "already_saved": 0, "needs_review": 0, "failed": 0, "uncertain": 0}
    for outcome in outcomes:
        counts[outcome["outcome"]] += 1
    return {"outcomes": outcomes, "counts": counts}


def _bulk_create_person(body, person, index, current_user, person_ids, timed, day):
    ref = person.ref or person.employee_id or (f"row:{person.employee_db_id}" if person.employee_db_id else str(index))
    name = person.employee_name
    attempted = None
    try:
        if not (person.position or "").strip():
            return _bulk_outcome(ref, name, "failed", reason="Give the position for this person.")
        if not (person.employee_db_id or (person.employee_id or "").strip()):
            return _bulk_outcome(ref, name, "failed", reason="Pick an employee or enter their mine number.")
        person_link, name = _resolve_person_link(
            person.employee_id or None, person.employee_db_id, person.employee_name, current_user)
        dates = neighbour_dates(body.date) if timed else [day.isoformat()]
        with _BULK_CREATE_LOCK:
            candidates = _bulk_candidates(person_link, dates)
            live = [r for r in candidates if str(r.get("status") or "pending").lower() not in INACTIVE_STATUSES]
            visible, hidden = [], []
            for row in live:
                (visible if row_visible(current_user, "overtime", row, supabase, person_ids) else hidden).append(row)

            if timed:
                mine_window = time_window(body.date, body.start_time, body.end_time)
                equivalent = overlap = None
                for row in visible:
                    window = time_window(row.get("date"), row.get("start_time"), row.get("end_time"))
                    if window is None or mine_window is None:
                        continue
                    if mine_window[0] < window[1] and window[0] < mine_window[1]:
                        if overlap is None:
                            overlap = row
                        if window == mine_window and _materials_match(
                                row, window, body.overtime_type, body.cost_centre, body.planning_status,
                                body.payout_method, body.reason, None, mine_window):
                            equivalent = row
                            break
                hidden_clash = any(
                    (lambda w: w is not None and mine_window is not None
                     and mine_window[0] < w[1] and w[0] < mine_window[1])(
                        time_window(r.get("date"), r.get("start_time"), r.get("end_time")))
                    for r in hidden)
                if equivalent is not None:
                    return _bulk_outcome(ref, name, "already_saved",
                                         record=_overtime_row(equivalent),
                                         existing=_existing_summary(equivalent))
                if overlap is not None:
                    same_window = time_window(overlap.get("date"), overlap.get("start_time"), overlap.get("end_time")) == mine_window
                    reason = (f"{name} already has overtime at this time with different details "
                              f"(request #{overlap.get('id')}) — review it before saving another.")
                    if not same_window:
                        reason = conflict_message(overlap)
                    return _bulk_outcome(ref, name, "needs_review",
                                         existing=_existing_summary(overlap), reason=reason)
                if hidden_clash:
                    return _bulk_outcome(ref, name, "needs_review",
                                         reason="This person already has overtime covering this time. "
                                                "Ask a manager to check the existing request.")
            else:
                def _ambiguous(row) -> bool:
                    if row.get("start_time") or row.get("end_time"):
                        return False
                    if str(row.get("date") or "")[:10] != day.isoformat():
                        return False
                    try:
                        return row.get("hours") is not None and float(row["hours"]) == float(body.hours)
                    except (TypeError, ValueError):
                        return False

                ambiguous = next((r for r in visible if _ambiguous(r)), None)
                if ambiguous is not None:
                    return _bulk_outcome(
                        ref, name, "needs_review", existing=_existing_summary(ambiguous),
                        reason=f"{name} already has a {body.hours:g} hours-only request on {body.date} "
                               f"(request #{ambiguous.get('id')}). Equal hours do not prove it is the "
                               f"same shift — review it before saving another.")
                if any(_ambiguous(r) for r in hidden):
                    return _bulk_outcome(ref, name, "needs_review",
                                         reason="This person already has a request for these hours on this date. "
                                                "Ask a manager to check the existing request.")

            data_to_insert = {
                "employee_name": name,
                **person_link,
                "position": person.position,
                "department": person.department,
                "cost_centre": body.cost_centre,
                "overtime_type": body.overtime_type,
                "planning_status": body.planning_status,
                "payout_method": body.payout_method,
                "date": body.date,
                "start_time": body.start_time if timed else None,
                "end_time": body.end_time if timed else None,
                "hours": None if timed else body.hours,
                "reason": body.reason,
                "contact_number": person.contact_number,
                "emergency_contact": person.emergency_contact,
                "notes": body.notes,
                "spares_used": body.spares_used or [],
                "status": "pending",
                "applied_date": datetime.utcnow().isoformat(),
            }
            data_to_insert = encode_json_fields(data_to_insert, ['spares_used'])
            attempted = data_to_insert
            response = supabase.table("overtime").insert(data_to_insert).execute()
        if hasattr(response, 'data') and response.data:
            return _bulk_outcome(ref, name, "saved", record=_overtime_row(rows(response)[0]))
        logger.error("Bulk overtime insert returned no row for ref %s", ref)
        return _bulk_outcome(ref, name, "uncertain",
                             reason="The save could not be confirmed. Check the overtime list before retrying.")
    except HTTPException as e:
        return _bulk_outcome(ref, name, "failed", reason=str(e.detail))
    except httpx.TransportError:
        if attempted is not None:
            recovered = _committed_overtime(attempted)
            if recovered is not None:
                return _bulk_outcome(ref, name, "saved", record=recovered)
        return _bulk_outcome(ref, name, "uncertain",
                             reason="The save could not be confirmed. Check the overtime list before retrying.")
    except Exception:
        logger.exception("Bulk overtime save failed for ref %s", ref)
        if attempted is not None:
            return _bulk_outcome(ref, name, "uncertain",
                                 reason="The save could not be confirmed. Check the overtime list before retrying.")
        return _bulk_outcome(ref, name, "failed", reason="This request could not be checked or saved.")


# POST bulk approve/reject — one request instead of N sequential PATCHes from the browser.
@router.post("/bulk-status", response_model=BulkStatusResponse)
async def bulk_update_overtime_status(
    body: BulkStatusUpdate,
    authorization: Optional[str] = Header(None),
    current_user: dict = Depends(get_current_user),
):
    levels_on = body.status == "approved" and _levels_enabled()
    if str(body.status or "").lower() == "rejected":
        check_reject_eligible(supabase, current_user)
    elif body.status == "approved" and not levels_on:
        await require_role('manager')(authorization)
    return await run_in_threadpool(_bulk_update_overtime_status, body, current_user, levels_on)


def _bulk_update_overtime_status(body: BulkStatusUpdate, current_user: dict, levels_on: bool = False):
    """Apply audited bulk decisions in a worker after authorization."""
    try:
        ids = list(dict.fromkeys(body.ids))
        requested = len(ids)
        person_ids = person_ids_for(supabase, current_user) if viewer_scope(current_user) is not None else None
        cols = "id,employee_id,status,date,start_time,end_time"
        if levels_on:
            cols += ",sig_level_1_by,sig_level_2_by,sig_level_3_by"
        targets = rows(
            supabase.table("overtime")
            .select(_link_columns(cols))
            .in_("id", ids)
            .execute()
        ) if ids else []
        if person_ids is not None:
            targets = [t for t in targets if row_visible(current_user, "overtime", t, supabase, person_ids)]
        updated: List[Dict[str, Any]] = []
        if levels_on:
            # Each row advances by its next unsigned level; the signer must be
            # eligible for that row's level. A rejected row clashing with
            # another live request is left out, counted failed.
            designation = resolve_designation(supabase, current_user)
            groups: Dict[int, List[Any]] = {}
            for t in targets:
                st = str(t.get("status") or "pending").lower()
                if st not in ("pending", "rejected"):
                    continue
                lvl = next_level(t)
                if lvl is None or designation is None or not can_sign(lvl, designation):
                    continue
                if st == "rejected":
                    clash = _overlapping_request(
                        t.get("employee_id"), t.get("date"), t.get("start_time"), t.get("end_time"),
                        ignore_id=t["id"], employee_db_id=t.get("employee_db_id"),
                    )
                    if clash:
                        continue
                groups.setdefault(lvl, []).append(t["id"])
            for lvl, gids in groups.items():
                payload: Dict[str, Any] = {
                    "status": "approved" if lvl == 3 else "pending",
                    **level_fields(lvl, current_user, body.approval_signature),
                }
                if lvl == 3:
                    payload.update(decision_stamp("approved", current_user))
                    if body.approval_signature is not None:
                        payload['approval_signature'] = body.approval_signature
                resp = supabase.table("overtime").update(payload).in_("id", gids).in_("status", ["pending", "rejected"]).execute()
                updated.extend(_overtime_row(row) for row in rows(resp))
        else:
            eligible: List[Any] = []
            for t in targets:
                st = str(t.get("status") or "pending").lower()
                if st == "pending":
                    eligible.append(t["id"])
                elif st == "rejected" and body.status == "approved":
                    clash = _overlapping_request(
                        t.get("employee_id"), t.get("date"), t.get("start_time"), t.get("end_time"),
                        ignore_id=t["id"], employee_db_id=t.get("employee_db_id"),
                    )
                    if not clash:
                        eligible.append(t["id"])
            data_to_update: Dict[str, Any] = {"status": body.status, **decision_stamp(body.status, current_user)}
            if body.status == 'approved' and body.approval_signature is not None:
                data_to_update['approval_signature'] = body.approval_signature

            if eligible:
                query = supabase.table("overtime").update(data_to_update).in_("id", eligible)
                if body.status == 'approved':
                    query = query.in_("status", ["pending", "rejected"])
                else:
                    query = query.eq("status", "pending")
                response = query.execute()
                updated = [_overtime_row(row) for row in rows(response)]
        succeeded = len(updated)
        failed = max(0, requested - succeeded)
        return BulkStatusResponse(succeeded=succeeded, failed=failed, updated=updated)
    except Exception as e:
        logger.error(f"Error bulk-updating overtime status: {str(e)}")
        raise server_error(e, "Bulk-updating overtime")

# POST bulk field edit — one request that rewrites the same unlocked fields on many
# records. Locked-status records (approved/paid/rejected) are skipped for non-managers
# with a per-record reason, exactly mirroring update_overtime's F03 gate.
@router.post("/bulk-edit", response_model=BulkEditResponse)
async def bulk_edit_overtime(
    body: BulkEditUpdate,
    authorization: Optional[str] = Header(None),
    current_user: dict = Depends(get_current_user),
):
    ids = list(dict.fromkeys(body.ids))
    patch = body.model_dump(exclude_unset=True)
    patch.pop("ids", None)
    if not patch:
        raise HTTPException(status_code=422, detail="Nothing to change: unlock at least one field.")
    try:
        existing = await run_in_threadpool(lambda: cast(List[Dict[str, Any]], (supabase.table("overtime").select(_link_columns("id,status,employee_id,date,start_time,end_time")).in_("id", ids).execute()).data or []))
        hidden: set = set()
        if viewer_scope(current_user) is not None:
            person_ids = await run_in_threadpool(person_ids_for, supabase, current_user)
            by_id = {row.get("id"): row for row in existing}
            hidden = {i for i in ids if by_id.get(i) is None or not row_visible(current_user, "overtime", by_id[i], supabase, person_ids)}
        status_of = {row.get("id"): (row.get("status") or "pending").lower() for row in existing}
        locked = [i for i in ids if status_of.get(i) in _OT_LOCKED_STATUSES and i not in hidden]
        editable = [i for i in ids if i not in locked and i not in hidden]
        errors: List[str] = [f"Request #{i} was not found." for i in ids if i in hidden]
        if locked:
            try:
                await require_role("manager")(authorization)
                editable = [i for i in ids if i not in hidden]
                locked = []
            except HTTPException:
                errors.extend(f"Request #{i} is {status_of.get(i)} — only a manager can change it." for i in locked)
        if "start_time" in patch:
            # New times drive the hours, exactly as a single edit that switches to times does.
            patch["hours"] = None
        if patch.get("date") or "start_time" in patch:
            # A moved date/time that has not been reached on the site clock yet is refused per request, naming the reason.
            future_rows = {row.get("id"): row for row in existing}
            for i in list(editable):
                row = future_rows.get(i)
                if not row:
                    continue
                merged_future = {**row, **{k: patch[k] for k in ("date", "start_time", "end_time") if k in patch}}
                refusal = _future_refusal(merged_future.get("date"), merged_future.get("start_time"), merged_future.get("end_time"))
                if refusal:
                    editable.remove(i)
                    errors.append(f"Request #{i} was not moved: {refusal}")
            # Moving requests to another date or time must not land them on top of the person's other live requests.
            by_id = {row.get("id"): row for row in existing}
            for i in list(editable):
                row = by_id.get(i)
                if not row or str(row.get("status") or "pending").lower() in INACTIVE_STATUSES:
                    continue
                merged = {**row, **{k: patch[k] for k in ("date", "start_time", "end_time") if patch.get(k)}}
                clash = await run_in_threadpool(_overlapping_request, row.get("employee_id"), merged.get("date"), merged.get("start_time"), merged.get("end_time"), ignore_id=i, employee_db_id=row.get("employee_db_id"))
                if clash:
                    editable.remove(i)
                    errors.append(f"Request #{i} was not moved: {conflict_message(clash)}")
        updated = []
        if editable:
            response = await run_in_threadpool(lambda: supabase.table("overtime").update(patch).in_("id", editable).execute())
            updated_rows = cast(List[Dict[str, Any]], response.data or [])
            updated = [_overtime_row(row) for row in updated_rows]
        got = {row.get("id") for row in updated}
        missing = [i for i in editable if i not in got]
        errors.extend(f"Request #{i} was not found." for i in missing)
        succeeded = len(updated)
        return BulkEditResponse(succeeded=succeeded, failed=len(ids) - succeeded, errors=errors[:25], updated=updated)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error bulk-editing overtime: {str(e)}")
        raise server_error(e, "Bulk-editing overtime")


# PATCH update overtime
@router.patch("/{overtime_id}")
async def update_overtime(overtime_id: int, updated: OvertimeUpdate, authorization: Optional[str] = Header(None), current_user: dict = Depends(get_current_user)):
    # Any edit requires a signed-in user (current_user). Rejecting is for
    # designated signers only (never admin accounts); approving signs the next
    # signature level and is governed by designation eligibility, checked below.
    levels_on = _levels_enabled()
    if str(updated.status or "").lower() == "rejected":
        check_reject_eligible(supabase, current_user)
    elif str(updated.status or "").lower() == "approved" and not levels_on:
        await require_role('manager')(authorization)
    try:
        logger.info(f"Updating overtime {overtime_id}")
        
        existing_row = await run_in_threadpool(get_or_404, supabase, "overtime", overtime_id, detail="Overtime not found")
        person_ids = await run_in_threadpool(person_ids_for, supabase, current_user)
        if viewer_scope(current_user) is not None:
            await run_in_threadpool(assert_row_visible, current_user, "overtime", existing_row, supabase, person_ids, detail="Overtime not found")

        # exclude_unset, not a None-filter: an explicitly-sent null must clear the
        # field, not be silently dropped. See work_orders (backend edec24a).
        data_to_update = updated.model_dump(exclude_unset=True)
        assert_unchanged(existing_row, data_to_update.pop('expected_updated_at', None))
        if existing_row.get("employee_db_id") is not None and "employee_id" in data_to_update:
            if (data_to_update.pop("employee_id") or "") != (existing_row.get("employee_id") or ""):
                raise HTTPException(422, detail="The employee link on this overtime request cannot be changed.")

        # A level signing: status='approved' signs the next unsigned level and
        # only the level-3 signing lands the request on 'approved'; interim
        # signings stay 'pending' with their stamps on the record.
        signing_level: Optional[int] = None
        if levels_on and str(data_to_update.get('status') or '').lower() == 'approved':
            signing_level = next_level(existing_row)
            if signing_level is None:
                raise HTTPException(status_code=409, detail="This overtime request already has all three signatures.")
            designation = await run_in_threadpool(resolve_designation, supabase, current_user)
            check_level_eligible(designation, signing_level)
            drawn_signature = data_to_update.get('approval_signature')
            data_to_update['status'] = 'approved' if signing_level == 3 else 'pending'
            data_to_update.update(level_fields(signing_level, current_user, drawn_signature))
            if signing_level < 3:
                data_to_update.pop('approval_signature', None)

        existing_status = (existing_row.get("status") or "pending").lower()
        if existing_status in _OT_LOCKED_STATUSES and data_to_update and signing_level is None:
            await require_role("manager")(authorization)

        # The approver and the time are the server's to set (from the session); only the status and the drawn signature
        # come from the browser, and both need a manager — unless this save is a level signing, whose eligibility
        # was just checked against the signer's designation above.
        _OT_LIFECYCLE_FIELDS = frozenset({'status', 'approval_signature'})
        if signing_level is not None:
            pass
        elif _OT_LIFECYCLE_FIELDS.intersection(data_to_update):
            status_val = data_to_update.get('status')
            if status_val is not None and status_val not in ('approved', 'rejected'):
                await require_role('manager')(authorization)
            elif 'approval_signature' in data_to_update and str(status_val or '').lower() != 'rejected':
                await require_role('manager')(authorization)
        data_to_update.update(decision_stamp(data_to_update.get('status'), current_user))
        if 'spares_used' in data_to_update:
            data_to_update = encode_json_fields(data_to_update, ['spares_used'])

        # Moving a request onto another time, person or date, or reopening a rejected one, must not land on top of
        # another live request. Approving or rejecting leaves the time alone, so it is never blocked by this.
        merged = {**existing_row, **data_to_update}
        # Saving a new work date or times that the site clock has not reached yet is refused (a correction
        # back to a reached date/time, like the edit that fixes a wrongly-dated entry, passes). Edits that
        # leave date and times untouched — notes, approval — are not re-judged against the clock.
        if any(key in data_to_update for key in ('date', 'start_time', 'end_time')):
            future = _future_refusal(merged.get('date'), merged.get('start_time'), merged.get('end_time'))
            if future:
                raise HTTPException(status_code=422, detail=future)
        moved = any(key in data_to_update and data_to_update[key] != existing_row.get(key) for key in ('employee_id', 'date', 'start_time', 'end_time'))
        reopened = existing_status in INACTIVE_STATUSES and str(merged.get('status') or 'pending').lower() not in INACTIVE_STATUSES
        if viewer_scope(current_user) is not None and "employee_id" in data_to_update:
            assert person_ids is not None  # person_ids_for never returns None for a scoped viewer
            if str(data_to_update["employee_id"]) not in person_ids["register"]:
                raise HTTPException(status_code=404, detail="Overtime not found")
        if (moved or reopened) and str(merged.get('status') or 'pending').lower() not in INACTIVE_STATUSES:
            clash = await run_in_threadpool(_overlapping_request, merged.get('employee_id'), merged.get('date'), merged.get('start_time'), merged.get('end_time'), ignore_id=overtime_id, employee_db_id=merged.get('employee_db_id'))
            if clash:
                raise HTTPException(status_code=409, detail=conflict_message(clash))

        touch(existing_row, data_to_update)
        response = await run_in_threadpool(lambda: supabase.table("overtime").update(data_to_update).eq("id", overtime_id).execute())

        if hasattr(response, 'data') and response.data:
            return _overtime_row(rows(response)[0])
        else:
            raise server_error(RuntimeError("Supabase returned no row for the update"), "Updating overtime")
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating overtime: {str(e)}")
        raise server_error(e, "Updating overtime")

# DELETE overtime
@router.delete("/{overtime_id}")
async def delete_overtime(
    overtime_id: int,
    authorization: Optional[str] = Header(None),
    current_user: dict = Depends(get_current_user),
):
    await require_role('manager')(authorization)
    return await run_in_threadpool(_delete_overtime, overtime_id, current_user)


def _delete_overtime(overtime_id: int, current_user: dict):
    """Keep delete, scope checks, trash and audit work off the event loop."""
    try:
        logger.info(f"Deleting overtime {overtime_id}")
        
        # Check if exists
        existing = get_or_404(supabase, "overtime", overtime_id, detail="Overtime not found")
        if viewer_scope(current_user) is not None:
            assert_row_visible(current_user, "overtime", existing, supabase,
                               person_ids_for(supabase, current_user), detail="Overtime not found")
        if str(existing.get("status") or "pending").lower() in ("approved", "paid"):
            raise HTTPException(status_code=409, detail="Approved or paid overtime cannot be deleted: it may already have been counted in payroll. Cancel it instead; that keeps the history.")
        
        supabase.table("overtime").delete().eq("id", overtime_id).execute()
        
        return {"success": True, "message": "Overtime deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting overtime: {str(e)}")
        raise server_error(e, "Deleting overtime")


# ---------- POST take-as-leave: approved lieu OT becomes a linked approved leave ----------
@router.post("/{overtime_id}/take-as-leave")
async def take_as_leave(
    overtime_id: int,
    body: TakeAsLeaveInput,
    authorization: Optional[str] = Header(None),
    current_user: dict = Depends(get_current_user),
):
    # Recording taken lieu leave is approval-equivalent (it creates an APPROVED
    # leave outright), so it needs the same manager authority as approving.
    await require_role("manager")(authorization)
    return await run_in_threadpool(_take_as_leave, overtime_id, body, current_user)


def _take_as_leave(overtime_id: int, body: TakeAsLeaveInput, current_user: dict):
    """Create linked lieu leave in a worker after the manager check."""
    if body.end_date < body.start_date:
        raise HTTPException(status_code=422, detail="The leave cannot end before it starts.")
    try:
        ot = get_or_404(supabase, "overtime", overtime_id, detail="Overtime not found")
        if viewer_scope(current_user) is not None:
            assert_row_visible(current_user, "overtime", ot, supabase,
                               person_ids_for(supabase, current_user), detail="Overtime not found")
        if ot.get("status") != "approved":
            raise HTTPException(status_code=422, detail="Only approved overtime can be taken as leave.")
        if ot.get("payout_method") != "lieu":
            raise HTTPException(status_code=422, detail="Only overtime owed as leave can be taken as leave.")
        existing = (supabase.table("leaves").select("*").eq("overtime_id", overtime_id).execute()).data or []
        if existing:
            return {"created": False, "leave": existing[0]}
        if not ot.get("employee_id"):
            raise HTTPException(422, detail="Add the employee’s mine number in Personnel before recording leave in lieu.")
        if not employee_number_on_register(supabase, ot.get("employee_id")):
            raise HTTPException(422, detail="This employee number is not on the employee register. Add the person in Employees first, with their employee number.")
        # The lieu leave is real leave: it must not land on days the person already has leave.
        leave_clash = overlapping_leave(supabase, ot.get("employee_id"), body.start_date, body.end_date)
        if leave_clash:
            raise HTTPException(status_code=409, detail=leave_conflict_message(leave_clash))
        leave_data = {
            "employee_id": ot.get("employee_id"),
            "employee_name": ot.get("employee_name"),
            "position": ot.get("position") or "",
            "contact_number": ot.get("contact_number") or "",
            "leave_type": "lieu",
            "start_date": body.start_date.isoformat(),
            "end_date": body.end_date.isoformat(),
            "total_days": (body.end_date - body.start_date).days + 1,
            "reason": f"Leave in lieu of overtime worked {ot.get("date")} (OT #{overtime_id})",
            "status": "approved",
            "applied_date": datetime.utcnow().isoformat(),
            "overtime_id": overtime_id,
        }
        if has_columns(supabase, "leaves", ("approved_by", "approved_at")):
            leave_data.update(decision_stamp("approved", current_user))
        created = (supabase.table("leaves").insert(leave_data).execute()).data or []
        if not created:
            raise server_error(RuntimeError("Supabase returned no row for the leave insert"), "Taking lieu leave")
        return {"created": True, "leave": created[0]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error taking lieu leave: {str(e)}")
        raise server_error(e, "Taking lieu leave")



# ── Analyze — reads reason text + volume/trend, no external AI API required ────────
# No external AI API: polars aggregation with a pure-Python fallback,
# rule-based problem areas/recommendations. The frontend
# sends whatever it already has on screen (i.e. the currently filtered records), so
# analysis is automatically scoped to whatever dates/status/type/employee(s) are
# selected — this endpoint never queries the DB itself.

try:
    import polars as pl
    _POLARS = True
except ImportError:
    _POLARS = False
    logger.warning("polars not installed — overtime analysis falling back to pure-Python aggregation")

import re
from collections import Counter, defaultdict

_STOPWORDS = {
    'the', 'a', 'an', 'to', 'for', 'and', 'or', 'on', 'in', 'of', 'with', 'at', 'by',
    'from', 'was', 'were', 'is', 'are', 'this', 'that', 'be', 'been', 'as', 'due',
    'because', 'it', 'its', 'their', 'his', 'her', 'they', 'he', 'she', 'we', 'our',
    'not', 'no', 'yes', 'will', 'would', 'should', 'could', 'has', 'have', 'had',
    'per', 'into', 'out', 'up', 'down', 'over', 'after', 'before', 'during', 'so',
    'than', 'then', 'also', 'just', 'still', 'etc', 'work', 'overtime', 'ot',
}


def _hours(r: dict) -> float:
    h = r.get('hours')
    if h is not None:
        try:
            return float(h)
        except (TypeError, ValueError):
            pass
    start, end = r.get('start_time'), r.get('end_time')
    if not start or not end:
        return 0.0
    try:
        sh, sm = (int(x) for x in str(start).split(':')[:2])
        eh, em = (int(x) for x in str(end).split(':')[:2])
        mins = (eh * 60 + em) - (sh * 60 + sm)
        if mins < 0:
            mins += 24 * 60  # overnight shift
        return round(mins / 60, 2)
    except (ValueError, IndexError):
        return 0.0


def _tokenize(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-zA-Z][a-zA-Z0-9']*", text.lower()) if w not in _STOPWORDS and len(w) > 2]


def _ngrams(tokens: list[str], n: int) -> list[str]:
    return [' '.join(tokens[i:i + n]) for i in range(len(tokens) - n + 1)]


# Known recurring-task categories that should always be reported as ONE combined
# entry regardless of whatever equipment/location happens to be named alongside them
# — e.g. "winder daily checks" and "southwell daily checks" are the same routine task
# ("Daily Checks"), not two separate causes. User-identified; extend this list as more
# such categories come up rather than letting them fragment across n-grams.
KNOWN_CATEGORIES: list[tuple[str, str]] = [
    ('daily check', 'Daily Checks'),
    ('shaft exam', 'Shaft Exam'),
    ('declutch', 'Declutching'),
    ('loco breakdown', 'Loco Breakdown'),
    ('attended loco', 'Loco Breakdown'),
    ('loading station', 'Loading Station'),
]


def _categorize(reason: str) -> Optional[str]:
    low = reason.lower()
    for pattern, label in KNOWN_CATEGORIES:
        if pattern in low:
            return label
    return None


def _group_hours(records: list[dict], key_fn) -> dict:
    """Sum hours per group. Polars path for larger record sets, pure-Python fallback."""
    if _POLARS and len(records) > 20:
        try:
            rows = [{'_k': key_fn(r) or 'Unassigned', '_h': _hours(r)} for r in records]
            df = pl.DataFrame(rows)
            grouped = df.group_by('_k').agg(pl.col('_h').sum()).to_dicts()
            return {g['_k']: g['_h'] for g in grouped}
        except Exception:
            pass
    out: dict = defaultdict(float)
    for r in records:
        out[key_fn(r) or 'Unassigned'] += _hours(r)
    return dict(out)


def _date(r: dict):
    v = r.get('date')
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v)[:10])
    except ValueError:
        return None


WEEKDAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']


def _weekday(r: dict) -> Optional[int]:
    d = _date(r)
    return d.weekday() if d else None


def _start_hour(r: dict) -> Optional[int]:
    start = r.get('start_time')
    if not start:
        return None
    try:
        return int(str(start).split(':')[0]) % 24
    except (ValueError, IndexError):
        return None


def _split_halves(records: list[dict]):
    dated = [(r, _date(r)) for r in records]
    dated = [(r, d) for r, d in dated if d]
    if not dated:
        return [], []
    dated.sort(key=lambda x: x[1])
    mid = len(dated) // 2
    return [r for r, _ in dated[:mid]], [r for r, _ in dated[mid:]]


def _trend_direction(old_val: float, new_val: float) -> str:
    if old_val == 0 and new_val == 0:
        return 'stable'
    if old_val == 0:
        return 'worsening'
    delta = (new_val - old_val) / max(old_val, 1)
    if delta > 0.20:
        return 'worsening'
    if delta < -0.20:
        return 'improving'
    return 'stable'


def _iso_week_key(d: datetime) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _weekly_series(records: list[dict]) -> list[dict]:
    """Real week-by-week totals for the trend chart, not just an older/newer split."""
    weekly: dict = defaultdict(float)
    for r in records:
        d = _date(r)
        if d:
            weekly[_iso_week_key(d)] += _hours(r)
    return [{'week': k, 'hours': round(v, 1)} for k, v in sorted(weekly.items())]


def _equipment_names() -> list[str]:
    """Real equipment names from the register, lowercased — used so a reason-text
    mention can be reported as a CONFIRMED machine match, not just a frequent word.
    Best-effort: analysis still works (minus this one signal) if this fails."""
    try:
        r = supabase.table("equipment").select("name").limit(1000).execute()
        return sorted({str(row.get('name') or '').strip().lower() for row in rows(r) if len(str(row.get('name') or '').strip()) > 3})
    except Exception as e:
        logger.warning(f"Could not fetch equipment for cross-reference: {e}")
        return []


def _records_for_phrase(records: list[dict], phrase: str, known_labels: set[str]) -> list[dict]:
    """Every record that contributed to a given top-reasons phrase — the "drill down
    into the underlying records" set for that category. Mirrors exactly how the phrase
    was derived in the first place (a KNOWN_CATEGORIES label vs. a raw n-gram)."""
    out = []
    for r in records:
        reason = str(r.get('reason') or '')
        if phrase in known_labels:
            if _categorize(reason) == phrase:
                out.append(r)
        else:
            tokens = _tokenize(reason)
            if phrase in set(_ngrams(tokens, 2) + _ngrams(tokens, 3)):
                out.append(r)
    return out


class OvertimeAnalysisInput(BaseModel):
    records: List[Dict[str, Any]] = []
    period_label: Optional[str] = "selected period"


def _analyze_overtime(data: OvertimeAnalysisInput) -> dict:
    records = data.records
    total = len(records)
    total_hours = sum(_hours(r) for r in records)

    # ── Volume by employee / section / type ──────────────────────────────────
    emp_hours = _group_hours(records, lambda r: r.get('employee_name') or r.get('employee_id'))
    dept_hours = _group_hours(records, lambda r: r.get('department'))
    type_hours = _group_hours(records, lambda r: r.get('overtime_type'))

    top_employees = sorted(emp_hours.items(), key=lambda x: -x[1])[:5]
    top_depts = sorted(dept_hours.items(), key=lambda x: -x[1])[:5]

    double_time_hours = type_hours.get('weekend', 0) + type_hours.get('holiday', 0)
    double_time_pct = round(double_time_hours / total_hours * 100) if total_hours else 0

    # ── Machines mentioned — cross-referenced against the real Equipment register, so
    # this is a CONFIRMED match, not just a frequent word (there's no structured
    # machine field on overtime records, only free-text `reason`). ───────────────────
    equipment_names = _equipment_names()
    machine_hours: dict = defaultdict(float)
    machine_count: Counter = Counter()
    if equipment_names:
        for r in records:
            reason_low = str(r.get('reason') or '').lower()
            if not reason_low:
                continue
            h = _hours(r)
            for name in equipment_names:
                if name in reason_low:
                    machine_hours[name] += h
                    machine_count[name] += 1
    top_machines = sorted(
        ({'name': n.title(), 'count': c, 'hours': round(machine_hours[n], 1)} for n, c in machine_count.items()),
        key=lambda x: -x['hours'],
    )[:8]

    # ── Text mining on `reason` — bigrams/trigrams surface multi-word causes
    # like "5 level" or "rope change" that single-word frequency would miss. A
    # record matching a KNOWN_CATEGORIES pattern is bucketed under that one
    # canonical label instead — it doesn't also get fragmented into n-grams. ──
    phrase_hours: dict = defaultdict(float)
    phrase_count: Counter = Counter()
    for r in records:
        reason = str(r.get('reason') or '')
        h = _hours(r)
        category = _categorize(reason)
        if category:
            phrase_hours[category] += h
            phrase_count[category] += 1
            continue
        tokens = _tokenize(reason)
        phrases = set(_ngrams(tokens, 2) + _ngrams(tokens, 3))
        for p in phrases:
            phrase_hours[p] += h
            phrase_count[p] += 1

    # A bigram and the trigram it's part of ("winder daily" / "winder daily checks")
    # describe the same underlying task at different n-gram lengths, not two separate
    # recurring causes — collapse a shorter phrase into a longer one already kept
    # when it's a substring AND its count is essentially the same occurrence set
    # (allowing some slack since the longer phrase can't match every occurrence of
    # the shorter one, e.g. free-text variation at the start/end of the sentence).
    candidates = [{'phrase': p, 'count': c, 'hours': round(phrase_hours[p], 1)} for p, c in phrase_count.items() if c >= 2]
    candidates.sort(key=lambda x: (-len(x['phrase'].split()), -x['count']))
    deduped_phrases: list[dict] = []
    for cand in candidates:
        if any(cand['phrase'] in kept['phrase'] and cand['count'] <= kept['count'] * 1.15 for kept in deduped_phrases):
            continue
        deduped_phrases.append(cand)
    top_phrases = sorted(deduped_phrases, key=lambda x: (-x['count'], -x['hours']))[:8]

    # ── Category detail — drill-down data for each top recurring reason: who's most
    # affected, which weekday it clusters on, which spare (if any) keeps coming up
    # alongside it, and the underlying records themselves. ────────────────────────
    known_labels = {label for _, label in KNOWN_CATEGORIES}
    category_detail = []
    for p in top_phrases:
        recs = _records_for_phrase(records, p['phrase'], known_labels)
        if not recs:
            continue
        emp_hours_cat = _group_hours(recs, lambda r: r.get('employee_name') or r.get('employee_id'))
        top_emp_cat = max(emp_hours_cat.items(), key=lambda x: x[1])[0] if emp_hours_cat else None
        weekday_counts = Counter(wd for r in recs if (wd := _weekday(r)) is not None)
        top_weekday = WEEKDAY_LABELS[weekday_counts.most_common(1)[0][0]] if weekday_counts else None
        spare_counts: Counter = Counter()
        for r in recs:
            for s in (r.get('spares_used') or []):
                name = str((s or {}).get('name') or '').strip()
                if name:
                    spare_counts[name] += 1
        top_spare = spare_counts.most_common(1)[0][0] if spare_counts else None
        detail_records = sorted(
            [{'employee_name': r.get('employee_name') or r.get('employee_id') or 'Unknown',
              'date': r.get('date'), 'hours': round(_hours(r), 1),
              'reason': str(r.get('reason') or '')[:120]} for r in recs],
            key=lambda x: x['date'] or '', reverse=True,
        )[:15]
        category_detail.append({
            'category': p['phrase'], 'instances': p['count'], 'hours': p['hours'],
            'avg_hours': round(p['hours'] / p['count'], 1) if p['count'] else 0,
            'pct_of_total': round(p['hours'] / total_hours * 100) if total_hours else 0,
            'top_weekday': top_weekday, 'top_employee': top_emp_cat, 'top_spare': top_spare,
            'records': detail_records,
        })

    # ── Trend — a real week-by-week series for the chart, plus the older/newer-half
    # direction (still used for the qualitative "worsening/improving/stable" framing
    # elsewhere) ───────────────────────────────────────────────────────────────────
    weekly_series = _weekly_series(records)
    older, newer = _split_halves(records)
    older_hours = sum(_hours(r) for r in older)
    newer_hours = sum(_hours(r) for r in newer)
    trend_dir = _trend_direction(older_hours, newer_hours)
    trends = []
    if total > 0:
        trends.append({
            'metric': 'Overtime Volume',
            'direction': trend_dir,
            'insight': f"{newer_hours:.1f}h in the second half of the period vs {older_hours:.1f}h in the first half."
                       + (' Overtime is trending up — review staffing levels.' if trend_dir == 'worsening'
                          else ' Overtime is trending down.' if trend_dir == 'improving' else ' Overtime volume is stable.'),
            'older_hours': round(older_hours, 1),
            'newer_hours': round(newer_hours, 1),
        })

    # ── When overtime happens — hour-of-day × weekday, weighted by hours (not just
    # count of starts). Only records with a real start_time can be placed on an hour
    # axis; the "pressed for time" hours-only fast path has no time to bucket. Also
    # keeps the actual entries behind each cell (capped, largest first) so the
    # frontend can show "what happened here" on hover/click, not just a number. ────
    hour_weekday_hours = [[0.0] * 7 for _ in range(24)]
    punch_records: dict = defaultdict(list)
    for r in records:
        wd, hr = _weekday(r), _start_hour(r)
        if wd is None or hr is None:
            continue
        h = _hours(r)
        hour_weekday_hours[hr][wd] += h
        if h > 0:
            punch_records[f"{hr}-{wd}"].append({
                'employee_name': r.get('employee_name') or r.get('employee_id') or 'Unknown',
                'hours': round(h, 1),
                'reason': (r.get('reason') or '')[:100],
                'date': r.get('date'),
            })
    hour_weekday_hours = [[round(v, 1) for v in row] for row in hour_weekday_hours]
    for key, entries in punch_records.items():
        entries.sort(key=lambda x: -x['hours'])
        punch_records[key] = entries[:12]

    # ── Problem areas ─────────────────────────────────────────────────────────
    problem_areas = []

    if top_employees and total_hours > 0:
        top_name, top_h = top_employees[0]
        top_share = round(top_h / total_hours * 100)
        if top_share >= 25 and len(records) >= 4:
            problem_areas.append({
                'title': f'Overtime Concentrated on {top_name}',
                'description': f'{top_name} accounts for {top_h:.1f}h ({top_share}%) of all overtime hours in this view.',
                'severity': 'high' if top_share >= 40 else 'medium',
            })

    if top_depts and total_hours > 0:
        top_dept, top_dh = top_depts[0]
        dept_share = round(top_dh / total_hours * 100)
        if top_dept != 'Unassigned' and dept_share >= 40 and len(top_depts) > 1:
            problem_areas.append({
                'title': f'{top_dept} Carries a Disproportionate Overtime Load',
                'description': f'{top_dept} accounts for {top_dh:.1f}h ({dept_share}%) of overtime — investigate staffing levels for this section.',
                'severity': 'medium',
            })

    if double_time_pct >= 30 and total_hours > 0:
        problem_areas.append({
            'title': 'High Weekend/Holiday (2.0x) Overtime Share',
            'description': f'{double_time_hours:.1f}h ({double_time_pct}%) of overtime is at the double-time rate — the most expensive kind.',
            'severity': 'high' if double_time_pct >= 50 else 'medium',
        })

    for p in top_phrases[:3]:
        if p['count'] >= 3:
            problem_areas.append({
                'title': f"Recurring Cause: \"{p['phrase']}\"",
                'description': f"\"{p['phrase']}\" appears in {p['count']} overtime reasons, totalling {p['hours']}h — either a routine task that could move into normal shift hours, or a recurring fault worth a permanent fix. Worth a look either way.",
                'severity': 'high' if p['count'] >= 5 else 'medium',
            })

    sev_order = {'critical': 0, 'high': 1, 'medium': 2, 'low': 3}
    problem_areas.sort(key=lambda p: sev_order.get(p['severity'], 4))

    # ── Recommendations (rule-based, prioritised) ─────────────────────────────
    recommendations = []

    if top_employees and total_hours > 0 and round(top_employees[0][1] / total_hours * 100) >= 25:
        recommendations.append({
            'priority': 'short_term',
            'action': f'Redistribute overtime load away from {top_employees[0][0]}',
            'rationale': 'A single employee carrying a large share of overtime risks burnout and creates a staffing single point of failure.',
            'target': 'Next roster cycle',
        })

    for p in top_phrases[:3]:
        if p['count'] >= 3:
            recommendations.append({
                'priority': 'short_term',
                'action': f"Review recurring overtime driver: \"{p['phrase']}\"",
                'rationale': f"Logged {p['count']} times ({p['hours']}h total). If it's routine work, consider moving it into normal shift hours; if it's a recurring fault, a preventive fix would be cheaper than repeat overtime.",
                'target': 'Within 2 weeks',
            })

    # Spare-parts correlation — a category that keeps needing the same spare is a
    # concrete, checkable lead (equipment reliability / spare availability), stronger
    # than the generic "review this" recommendation above.
    for cat in category_detail[:3]:
        if cat['top_spare'] and cat['instances'] >= 3:
            recommendations.append({
                'priority': 'short_term',
                'action': f"Investigate equipment reliability behind \"{cat['category']}\"",
                'rationale': f"\"{cat['top_spare']}\" recurs alongside this category ({cat['instances']} instances, {cat['hours']}h) — worth checking whether preventive maintenance, a spare-availability issue, or equipment condition is driving the repeat need.",
                'target': 'Within 2 weeks',
            })

    if double_time_pct >= 30 and total_hours > 0:
        recommendations.append({
            'priority': 'short_term',
            'action': 'Evaluate shift restructuring to reduce weekend/holiday overtime exposure',
            'rationale': f'{double_time_pct}% of overtime is at the 2.0x rate — the highest-cost category.',
            'target': 'Next scheduling review',
        })

    if trend_dir == 'worsening':
        recommendations.append({
            'priority': 'short_term',
            'action': 'Review current staffing levels — overtime volume is trending up',
            'rationale': f'Hours rose from {older_hours:.1f}h to {newer_hours:.1f}h across the period.',
            'target': 'This month',
        })

    recommendations.append({
        'priority': 'long_term',
        'action': 'Establish a monthly overtime review with section heads',
        'rationale': 'Regular review catches recurring drivers (equipment, staffing gaps, seasonal load) before they become entrenched.',
        'target': 'Monthly recurring',
    })

    # ── Summary ───────────────────────────────────────────────────────────────
    if total == 0:
        summary = 'No overtime records in the current view — adjust the filters to include some, or there is genuinely nothing to analyse for this selection.'
    else:
        parts = []
        if problem_areas:
            parts.append(problem_areas[0]['title'].lower())
        if top_phrases:
            parts.append(f"top recurring cause \"{top_phrases[0]['phrase']}\" ({top_phrases[0]['count']}x)")
        concern_str = ('; '.join(parts) + '.') if parts else 'no major concentration or recurrence concerns identified.'
        summary = (
            f"{total} overtime record(s) analysed, {total_hours:.1f}h total. "
            f"Trend: {trend_dir}. Key concern: {concern_str} "
            f"{len(recommendations)} recommendation(s) generated."
        )

    # ── Response — 4 explicit sections: what the data shows (facts), what recurs
    # (patterns, still descriptive), what might explain it (interpretation, not fact),
    # and what to do about it. Kept as one flat top-level shape rather than nesting
    # under 4 keys, so a chart binding directly to e.g. `weekly_series` doesn't need an
    # extra path segment — the *section* each field belongs to is a frontend grouping
    # concern (which card it renders under), not a backend data-shape concern. ────────
    return {
        'summary': summary,
        # Observed facts — plain tallies for this selection, no interpretation.
        'total_hours': round(total_hours, 1),
        'total_instances': total,
        'employees_involved': len(emp_hours),
        'sections_involved': len([d for d in dept_hours if d != 'Unassigned']),
        'avg_hours_per_instance': round(total_hours / total, 1) if total else 0,
        'avg_hours_per_employee': round(total_hours / len(emp_hours), 1) if emp_hours else 0,
        'double_time_pct': double_time_pct,
        # Patterns — recurring/descriptive, still data not interpretation.
        'top_reasons': top_phrases,
        'category_detail': category_detail,
        'top_machines': top_machines,
        'top_employees': [{'name': n, 'hours': round(h, 1)} for n, h in top_employees],
        'top_sections': [{'section': s, 'hours': round(h, 1)} for s, h in top_depts],
        'weekly_series': weekly_series,
        'trend_direction': trend_dir,
        'trends': trends,
        'hour_weekday_hours': hour_weekday_hours,
        'weekday_labels': WEEKDAY_LABELS,
        'punch_records': dict(punch_records),
        # Possible causes — interpretive hypotheses, not facts (see the "Possible
        # Causes" section heading on the frontend for that framing).
        'possible_causes': problem_areas,
        # Recommendations — practical actions to investigate.
        'recommendations': recommendations,
        '_source': 'polars-analysis' if _POLARS else 'pure-python-analysis',
        '_records_analysed': total,
        'generated_at': datetime.utcnow().isoformat(),
    }


@router.post("/analyze", dependencies=[Depends(get_current_user)])
async def analyze_overtime(data: OvertimeAnalysisInput):
    """
    Analyse overtime records (whatever the frontend currently has filtered) using
    polars aggregation (falls back to pure Python) plus rule-based text mining on
    the reason field. No external AI API required.
    """
    try:
        return await run_in_threadpool(_analyze_overtime, data)
    except Exception as e:
        logger.error(f"Overtime analysis error: {e}")
        raise server_error(e, "Analysis")
