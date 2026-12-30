from fastapi import APIRouter, HTTPException, Depends, Query

from starlette.concurrency import run_in_threadpool

from pydantic import BaseModel, Field, validator

from typing import Optional

from datetime import datetime, date

from app.shared_cache import LOOKUP_TTL, REGISTER_TTL, shared_cached
from app.clock import today_harare

from app.supabase_client import supabase, rows, one_row

from app.auth import get_current_user, require_role

from app.serialization import convert_dates_to_iso

from app.aggregation import count_by

from app.db_helpers import fetch_all_pages, get_or_404

from app.errors import server_error

from app.concurrency import assert_unchanged, touch

from app.ppe_conflicts import duplicate_message, existing_duplicate

from app.scope import apply_list_scope, assert_row_visible, person_ids_for, viewer_scope, person_in_scope, requested_department, exclude_separate_departments, SEPARATE_DEPARTMENTS

import logging

import json



logger = logging.getLogger(__name__)

router = APIRouter()



# Custom JSON encoder to handle date objects

class DateTimeEncoder(json.JSONEncoder):

    def default(self, obj):

        if isinstance(obj, (date, datetime)):

            return obj.isoformat()

        return super().default(obj)



# Pydantic Models

class PPEIssueCreate(BaseModel):

    # The person copies are optional because the server stamps them from the employee register on every create

    # (client copies are ignored). The stable Personnel ID is preferred; legacy clients can send a mine number.

    employee_name: Optional[str] = None

    employee_id: Optional[str] = None
    employee_db_id: Optional[int] = Field(default=None, gt=0)

    department: Optional[str] = None

    position: Optional[str] = None

    ppe_type: str = Field(..., min_length=1)

    item_name: str = Field(..., min_length=1)

    size: Optional[str] = None

    issue_date: date

    expiry_date: Optional[date] = None

    condition: str = Field(default="good")

    status: str = Field(default="active")

    notes: Optional[str] = None

    issued_by: Optional[str] = None

    location: Optional[str] = None

    mine_section: Optional[str] = None

    # This issue replaces an item that failed before its expiry; failure_reason (optional) says what failed. A reason

    # without the flag is dropped, so the flag alone decides what the "Premature failures" filter shows.

    premature_failure: bool = False

    failure_reason: Optional[str] = Field(default=None, max_length=300)



    # An extra ("bonus") issue: recorded in the record's history only; the anchor issue and its expiry
    # (the next due date) stay exactly as they are. Meaningful only when the person already holds this kind.
    bonus_issue: bool = False

    @validator('failure_reason', always=True)

    def reason_only_with_the_flag(cls, v, values):

        v = (v or '').strip() or None

        return v if values.get('premature_failure') else None



    class Config:

        json_encoders = {

            date: lambda v: v.isoformat(),

            datetime: lambda v: v.isoformat()

        }



class PPEIssueUpdate(BaseModel):
    employee_db_id: Optional[int] = Field(default=None, gt=0)

    employee_name: Optional[str] = None

    employee_id: Optional[str] = None

    department: Optional[str] = None

    position: Optional[str] = None

    ppe_type: Optional[str] = None

    item_name: Optional[str] = None

    size: Optional[str] = None

    issue_date: Optional[date] = None

    expiry_date: Optional[date] = None

    condition: Optional[str] = None

    status: Optional[str] = None

    notes: Optional[str] = None

    issued_by: Optional[str] = None

    location: Optional[str] = None

    mine_section: Optional[str] = None

    premature_failure: Optional[bool] = None

    bonus_issue: Optional[bool] = None

    failure_reason: Optional[str] = Field(default=None, max_length=300)

    # The updated_at the edit form was opened with; a save is refused if the record has changed since (app/concurrency.py).

    expected_updated_at: Optional[str] = None



    class Config:

        json_encoders = {

            date: lambda v: v.isoformat(),

            datetime: lambda v: v.isoformat()

        }



# The register stamps the person. PPE rows copy the holder's number, name, position, department and section so lists

# read without a join, but the employee register owns those values: every create and every move to another person

# overwrites the copies from the register row and ignores what the client sent. An unknown mine number is refused

# with a plain sentence, not a 500.

def _like_literal(value: str) -> str:

    """Escape the LIKE pattern characters so an ilike filter matches literally."""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")





def _register_employee(employee_id: str):

    """The register row for this mine number (case-insensitive exact), or None."""

    want = (employee_id or "").strip().upper()

    if not want:

        return None

    found = supabase.table("employees").select(

        "id,employee_id,first_name,last_name,designation,department,section"

    ).ilike("employee_id", _like_literal(employee_id.strip())).execute()

    for row in rows(found):

        if (row.get("employee_id") or "").strip().upper() == want:

            return row

    return None





def _stamp_person(data: dict, person: dict) -> dict:

    """Overwrite the person copies (and the id's spelling) from the register row."""

    data["employee_id"] = (person.get("employee_id") or "").strip() or None
    if person.get("id") is not None:
        data["employee_db_id"] = person["id"]
    else:
        data.pop("employee_db_id", None)

    data["employee_name"] = " ".join(f"{person.get('first_name') or ''} {person.get('last_name') or ''}".split())

    data["position"] = person.get("designation") or ""

    data["department"] = person.get("department") or ""

    data["mine_section"] = person.get("section") or ""

    return data





def _settle_premature(patch: dict, existing: dict) -> None:

    """Keep the premature-failure pair consistent on an edit: unticking clears the reason, a reason only stands with

    the flag (sent now or already stored), and an explicit null flag means 'not premature' (the column is NOT NULL)."""

    if "premature_failure" in patch:

        patch["premature_failure"] = bool(patch["premature_failure"])

    if "failure_reason" in patch:

        patch["failure_reason"] = (patch["failure_reason"] or "").strip() or None

    flagged = patch.get("premature_failure", bool(existing.get("premature_failure")))

    if not flagged and ("premature_failure" in patch or patch.get("failure_reason")):

        patch["failure_reason"] = None





def _resolve_person_or_422(employee_id: Optional[str], employee_db_id: Optional[int] = None) -> dict:
    if employee_db_id is None:
        person = _register_employee(employee_id or "")
    else:
        person = one_row(supabase.table("employees").select(
            "id,employee_id,first_name,last_name,designation,department,section"
        ).eq("id", employee_db_id).execute())
    if person is None:
        detail = "That person is not on the employee register." if employee_db_id else "That mine number is not on the employee register."
        raise HTTPException(status_code=422, detail=detail)

    return person



def _set_one_size(fields: dict, ppe_type: Optional[str]) -> None:
    """Use the shared size label for new helmets and cap lamp belts."""
    key = (ppe_type or "").strip().lower().replace(" ", "_")
    if key in {"helmet", "cap_lamp_belt"}:
        fields["size"] = "OSFA"


def _iso_date(value) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)[:10]


def _history_snapshot(row: dict) -> dict:
    """One past issue of a continuing record, as it was before the new issue replaced it."""
    return {
        "issue_date": _iso_date(row.get("issue_date")),
        "expiry_date": _iso_date(row.get("expiry_date")),
        "item_name": row.get("item_name"),
        "size": row.get("size"),
        "issued_by": row.get("issued_by"),
        "condition": row.get("condition"),
        "notes": row.get("notes"),
        "status": row.get("status"),
        "premature_failure": bool(row.get("premature_failure")),
        "bonus_issue": bool(row.get("bonus_issue")),
        "failure_reason": row.get("failure_reason"),
    }


def _bonus_snapshot(source: dict) -> dict:
    """One bonus (extra) issue, as entered: it joins the history but carries no expiry of its own, because
    the record's anchor issue — and therefore the next due date — does not move for it."""
    return {
        "issue_date": _iso_date(source.get("issue_date")),
        "expiry_date": None,
        "item_name": source.get("item_name"),
        "size": source.get("size"),
        "issued_by": source.get("issued_by"),
        "condition": source.get("condition"),
        "notes": source.get("notes"),
        "status": source.get("status"),
        "premature_failure": False,
        "failure_reason": None,
        "bonus_issue": True,
    }


def _continuing_record(person: dict, ppe_type: str) -> Optional[dict]:
    """The person's one continuing record for this kind of PPE, or None when they hold none yet.

    A re-issue folds into this record (the issue it replaces moves into its issue_history)
    instead of creating a second row nobody can tell apart. Identity is the person + kind only:
    department is a stamped copy that changes when someone moves, and a stored employee_db_id
    can go stale when register rows are recreated — neither may split one person's holding into
    two records. A match is the register row id OR the proper employee number (a legacy row
    with no link, or a stale link, still matches by number). An active record wins over a
    closed one; archived records are frozen history and never fold.
    """
    candidates: list[dict] = []
    if person.get("id") is not None:
        candidates += rows(supabase.table("ppe_records").select("*")
                           .eq("employee_db_id", person["id"]).eq("ppe_type", ppe_type).execute())
    if person.get("employee_id"):
        candidates += rows(supabase.table("ppe_records").select("*")
                           .eq("employee_id", person["employee_id"]).eq("ppe_type", ppe_type).execute())
    def _mine(r: dict) -> bool:
        # Exact re-check in Python as well as in the query: only this person's record for this kind counts.
        if str(r.get("ppe_type") or "") != ppe_type:
            return False
        if person.get("id") is not None and str(r.get("employee_db_id") or "") == str(person["id"]):
            return True
        return bool(person.get("employee_id")) \
            and str(r.get("employee_id") or "") == str(person["employee_id"])

    live = [r for r in candidates if _mine(r) and str(r.get("status") or "active").strip().lower() != "archived"]
    if not live:
        return None
    live.sort(key=lambda r: (_iso_date(r.get("issue_date")) or "", int(r.get("id") or 0)))
    actives = [r for r in live if str(r.get("status") or "active").strip().lower() == "active"]
    return (actives or live)[-1]

# Helper function to convert dates in records

# PPE Records Endpoints

@router.get("")

@shared_cached("ppe", REGISTER_TTL)
async def get_ppe_records(

    status: Optional[str] = None,

    ppe_type: Optional[str] = None,

    department: Optional[str] = None,

    location: Optional[str] = None,

    employee_id: Optional[str] = None,

    current_user: dict = Depends(get_current_user),

):

    person_ids = person_ids_for(supabase, current_user)

    try:

        asked = requested_department(current_user, department)

        query = supabase.table("ppe_records").select("*")



        if status and status != 'all':

            query = query.eq("status", status)

        if ppe_type and ppe_type != 'all':

            query = query.eq("ppe_type", ppe_type)

        if asked:

            query = query.eq("department", asked)

        elif isinstance(department, str) and department and department != 'all':

            query = query.eq("department", department)

        elif viewer_scope(current_user) is None:

            query = exclude_separate_departments(query)

        if location and location != 'all':

            query = query.eq("location", location)

        if employee_id and employee_id != 'all':

            query = query.eq("employee_id", employee_id)



        query = apply_list_scope(query, current_user, "ppe_records", supabase, person_ids)

        query = query.order("created_at", desc=True).order("id", desc=True)

        records = await run_in_threadpool(

            lambda: fetch_all_pages(lambda start, end: query.range(start, end).execute(), extract_rows=rows)

        )

        for record in records:

            convert_dates_to_iso(record)



        return records



    except Exception as e:

        logger.error(f"Error fetching PPE records: {str(e)}")

        raise server_error(e, "Loading PPE records")



@router.post("")

async def create_ppe_record(record: PPEIssueCreate, current_user: dict = Depends(get_current_user)):

    try:

        # The person must be on the register; the row keeps the register's copies and spelling, not the client's.

        person = _resolve_person_or_422(record.employee_id, record.employee_db_id)

        person_scope = viewer_scope(current_user)

        if person_scope is not None and not person_in_scope(person, person_scope):

            raise HTTPException(status_code=404, detail="Not found")



        # Convert Pydantic model to dict and handle date serialization

        data_to_insert = _stamp_person(record.model_dump(), person)
        _set_one_size(data_to_insert, record.ppe_type)

        bonus = bool(data_to_insert.pop("bonus_issue", False))



        # The same item issued to the same person on the same day twice is refused here, not just in the browser.

        clash = existing_duplicate(supabase, data_to_insert["employee_id"], record.ppe_type, record.issue_date,
                                   employee_db_id=data_to_insert.get("employee_db_id"))

        if clash:

            raise HTTPException(status_code=409, detail=duplicate_message(clash))

        

        # Ensure dates are properly formatted for database

        if data_to_insert.get('issue_date'):

            data_to_insert['issue_date'] = data_to_insert['issue_date'].isoformat()

        if data_to_insert.get('expiry_date'):

            data_to_insert['expiry_date'] = data_to_insert['expiry_date'].isoformat()

            

        data_to_insert["created_at"] = datetime.utcnow().isoformat()

        

        continuing = _continuing_record(person, record.ppe_type)

        if continuing:
            # One continuing record per item: the new issue takes over the record and the issue
            # it replaces moves into its history, instead of a second lookalike row.
            fold = {k: v for k, v in data_to_insert.items() if k != "created_at"}
            prior = continuing.get("issue_history")
            if bonus:
                # Extra issue: only the history grows; the anchor issue and its expiry stay put.
                fold = {"issue_history": [*(prior if isinstance(prior, list) else []), _bonus_snapshot(data_to_insert)], "updated_at": datetime.utcnow().isoformat()}
            else:
                fold["issue_history"] = [*(prior if isinstance(prior, list) else []), _history_snapshot(continuing)]
                fold["updated_at"] = datetime.utcnow().isoformat()
            response = supabase.table("ppe_records").update(fold).eq("id", continuing["id"]).execute()
        else:
            data_to_insert["issue_history"] = []
            response = supabase.table("ppe_records").insert(data_to_insert).execute()



        result = one_row(response)

        if result is not None:

            # Convert dates to ISO format for JSON response

            convert_dates_to_iso(result)

            return result

        else:

            raise server_error(RuntimeError("Supabase returned no row for the save"), "Creating PPE record")

            

    except Exception as e:

        logger.error(f"Error creating PPE record: {str(e)}")

        raise server_error(e, "Creating PPE record")



@router.get("/{record_id:int}")

async def get_ppe_record(record_id: int, current_user: dict = Depends(get_current_user)):

    try:

        result = get_or_404(supabase, "ppe_records", record_id, detail="PPE record not found")

        assert_row_visible(current_user, "ppe_records", result, supabase,

                           person_ids_for(supabase, current_user), detail="PPE record not found")

        convert_dates_to_iso(result)

        return result





    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error fetching PPE record: {str(e)}")

        raise server_error(e, "Loading PPE record")



@router.patch("/{record_id}")

async def update_ppe_record(record_id: int, updated: PPEIssueUpdate, current_user: dict = Depends(get_current_user)):

    try:

        existing = get_or_404(supabase, "ppe_records", record_id, detail="PPE record not found")

        if viewer_scope(current_user) is not None:

            assert_row_visible(current_user, "ppe_records", existing, supabase,

                               person_ids_for(supabase, current_user), detail="PPE record not found")



        # exclude_unset, not a None-filter: an explicitly-sent null must clear the

        # field, not be silently dropped. See work_orders (backend edec24a).

        data_to_update = updated.model_dump(exclude_unset=True)

        assert_unchanged(existing, data_to_update.pop('expected_updated_at', None))

        bonus = bool(data_to_update.pop("bonus_issue", None))

        _settle_premature(data_to_update, existing)



        # Moving the record to another person re-stamps the copies from the register; anything else leaves them alone.

        has_db_id = "employee_db_id" in data_to_update
        db_id = data_to_update.pop("employee_db_id", None)
        has_code = "employee_id" in data_to_update
        sent = data_to_update.pop("employee_id", None)
        if db_id is not None or has_code or has_db_id:
            # A legacy edit sends the old code on every save. A linked issue
            # always keeps its reference unless an explicit new person is picked.
            same_db = db_id is not None and str(db_id) == str(existing.get("employee_db_id"))
            same_code = (not has_db_id and sent is not None
                         and sent.strip().upper() == (existing.get("employee_id") or "").strip().upper())
            if not same_db and not same_code:
                new_person = _resolve_person_or_422(sent, db_id)
                move_scope = viewer_scope(current_user)
                if move_scope is not None and not person_in_scope(new_person, move_scope):
                    raise HTTPException(status_code=404, detail="PPE record not found")
                _stamp_person(data_to_update, new_person)
            else:
                for copy in ("employee_name", "department", "position", "mine_section"):
                    data_to_update.pop(copy, None)

        kind_changed = "ppe_type" in data_to_update and data_to_update["ppe_type"] != existing.get("ppe_type")
        if kind_changed or ("size" in data_to_update and data_to_update["size"] != existing.get("size")):
            _set_one_size(data_to_update, data_to_update.get("ppe_type", existing.get("ppe_type")))

        # Moving the item, the date or the person must not duplicate another issue.
        if any(k in data_to_update for k in ("employee_id", "employee_db_id", "ppe_type", "issue_date")):
            merged = {**existing, **data_to_update}
            clash = existing_duplicate(supabase, merged.get("employee_id"), merged.get("ppe_type"),
                                       merged.get("issue_date"), ignore_id=record_id,
                                       employee_db_id=merged.get("employee_db_id"))
            if clash:
                raise HTTPException(status_code=409, detail=duplicate_message(clash))

        # Convert dates to ISO format for database

        if data_to_update.get('issue_date'):

            data_to_update['issue_date'] = data_to_update['issue_date'].isoformat()

        if data_to_update.get('expiry_date'):

            data_to_update['expiry_date'] = data_to_update['expiry_date'].isoformat()

            

        prior = existing.get("issue_history")
        prior = prior if isinstance(prior, list) else []
        if bonus:
            # Extra issue: recorded in the history only — the anchor dates (the next due date) do not move.
            data_to_update = {"issue_history": [*prior, _bonus_snapshot({**existing, **data_to_update})]}
        elif data_to_update.get('issue_date') and str(data_to_update['issue_date'])[:10] != _iso_date(existing.get('issue_date')):
            # Renewing (a new issue date) keeps the issue it replaces in the record's history.
            data_to_update["issue_history"] = [*prior, _history_snapshot(existing)]

        touch(existing, data_to_update)

        

        response = supabase.table("ppe_records").update(data_to_update).eq("id", record_id).execute()



        result = one_row(response)

        if result is not None:

            convert_dates_to_iso(result)

            return result

        else:

            raise server_error(RuntimeError("Supabase returned no row for the update"), "Updating PPE record")

            

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error updating PPE record: {str(e)}")

        raise server_error(e, "Updating PPE record")



@router.delete("/{record_id}")

async def delete_ppe_record(record_id: int, current_user: dict = Depends(require_role('manager'))):

    try:

        existing = get_or_404(supabase, "ppe_records", record_id, detail="PPE record not found")

        if viewer_scope(current_user) is not None:

            assert_row_visible(current_user, "ppe_records", existing, supabase,

                               person_ids_for(supabase, current_user), detail="PPE record not found")



        supabase.table("ppe_records").delete().eq("id", record_id).execute()

        return {"success": True, "message": "PPE record deleted successfully"}

        

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error deleting PPE record: {str(e)}")

        raise server_error(e, "Deleting PPE record")



@router.get("/employee/{employee_id}")

async def get_employee_ppe_records(employee_id: str, department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):

    try:

        asked = requested_department(current_user, department)

        query = supabase.table("ppe_records").select("*").eq("employee_id", employee_id)

        if asked:

            query = query.eq("department", asked)

        elif viewer_scope(current_user) is None:

            query = exclude_separate_departments(query)

        query = apply_list_scope(

            query,

            current_user, "ppe_records", supabase, person_ids_for(supabase, current_user),

        ).order("issue_date", desc=True).order("id", desc=True)

        records = await run_in_threadpool(

            lambda: fetch_all_pages(lambda start, end: query.range(start, end).execute(), extract_rows=rows)

        )

        for record in records:

            convert_dates_to_iso(record)

            

        return records

        

    except Exception as e:

        logger.error(f"Error fetching employee PPE records: {str(e)}")

        raise server_error(e, "Loading employee PPE records")



# Statistics Endpoint

@router.get("/stats/summary")

async def get_ppe_stats(current_user: dict = Depends(get_current_user)):

    person_ids = person_ids_for(supabase, current_user)

    try:

        records_all = await run_in_threadpool(

            lambda: fetch_all_pages(

                lambda start, end: apply_list_scope(

                    supabase.table("ppe_records")

                    .select("id, employee_id, employee_db_id, status, condition, expiry_date, department")

                    .order("id"),

                    current_user, "ppe_records", supabase, person_ids)

                    .range(start, end)

                    .execute(),

                extract_rows=rows,

            )

        )

        if viewer_scope(current_user) is None:

            records_all = [r for r in records_all if (r.get("department") or "") not in SEPARATE_DEPARTMENTS]

        # Due counts follow the Due items list definitions (owner decision, 29 Dec 2026):
        # archived people (left the company) are excluded from the expiry buckets below,
        # matching the frontend, which never lists them as due. Only their ids/codes are
        # fetched (archived=true), and matching happens against records already in scope.
        archived_rows = await run_in_threadpool(
            lambda: fetch_all_pages(
                lambda start, end: supabase.table("employees")
                    .select("id, employee_id")
                    .eq("archived", True)
                    .order("id")
                    .range(start, end)
                    .execute(),
                extract_rows=rows,
            )
        )
        archived_db_ids = {r["id"] for r in archived_rows if r.get("id") is not None}
        archived_codes = {str(r["employee_id"]).strip().upper() for r in archived_rows if r.get("employee_id")}

        total_records = len(records_all)

        status_counts = count_by(records_all, 'status')

        condition_counts = count_by(records_all, 'condition')

        

        # Count expiring soon (within 30 days) and expired

        today = today_harare()

        expiring_soon = 0

        expired = 0

        invalid_expiry = 0



        for record in records_all:

            expiry_date_str = record.get('expiry_date')

            status = record.get('status', 'active')

            record_code = str(record.get("employee_id") or "").strip().upper()
            if (record.get("employee_db_id") is not None and record.get("employee_db_id") in archived_db_ids) or (record_code and record_code in archived_codes):
                continue

            if expiry_date_str and status == 'active':

                try:

                    expiry = datetime.strptime(expiry_date_str, '%Y-%m-%d').date()

                    days_until_expiry = (expiry - today).days



                    # Expiry today already counts as expired, matching the Due items
                    # list (owner decision, 29 Dec 2026); soon is then 1..30 days out.
                    if days_until_expiry <= 0:

                        expired += 1

                    elif days_until_expiry <= 30:

                        expiring_soon += 1

                except (ValueError, TypeError):

                    # Counted, not crashed on — and no longer silently dropped: a malformed
                    # expiry date must stay visible so the record can be repaired.

                    invalid_expiry += 1

                    continue



        unique_employees = len({
            ("code", str(r["employee_id"]).strip().upper()) if r.get("employee_id") else ("db", r["employee_db_id"])
            for r in records_all if r.get("employee_id") or r.get("employee_db_id")
        })

        

        return {

            "total_records": total_records,

            "unique_employees": unique_employees,

            "status_breakdown": status_counts,

            "condition_breakdown": condition_counts,

            "expiring_soon": expiring_soon,

            "expired": expired,

            "invalid_expiry": invalid_expiry

        }

        

    except Exception as e:

        logger.error(f"Error fetching PPE stats: {str(e)}")

        raise server_error(e, "Loading PPE stats")





# ─── PPE replacement matrix ────────────────────────────────────────────────────

# Default months-until-expiry per item type (calculated from the issue date). Overrides

# are stored in the ppe_matrix table (see supabase_migration_ppe_matrix.sql) and merged

# over these; the endpoints degrade gracefully to defaults if that table doesn't exist.



import calendar



# interval 0 = no expiry (item doesn't expire / isn't replaced on a schedule).

PPE_MATRIX_DEFAULTS = {

    "worksuit": 6, "gumboots": 6, "safety_shoes": 6,

    "helmet": 24, "Cap_lamp_belt": 24, "pneumo_jacket": 24, "harness": 24, "safety_chain_belt": 24,

    "vest": 3, "glasses": 3, "respirator": 1, "rainsuit": 6,

    "gloves": 0, "overall": 6,

}





def _add_months(iso_date, months):

    """issue date (YYYY-MM-DD) + N months → expiry date string, clamping day overflow."""

    if not iso_date or not months:

        return None

    try:

        d = date.fromisoformat(str(iso_date)[:10])

    except Exception:

        return None

    m = d.month - 1 + int(months)

    y = d.year + m // 12

    m = m % 12 + 1

    day = min(d.day, calendar.monthrange(y, m)[1])

    return date(y, m, day).isoformat()





def _matrix_overrides():

    """Company-wide {ppe_type: interval_months} from the ppe_matrix table, or {} if unavailable."""

    try:

        try:

            resp = supabase.table("ppe_matrix").select("ppe_type, interval_months, department").execute()

        except Exception:

            resp = supabase.table("ppe_matrix").select("ppe_type, interval_months").execute()

        company = {}

        for r in rows(resp):

            if not (r.get("department") or "").strip():

                company[r["ppe_type"]] = r["interval_months"]

        return company

    except Exception as e:

        logger.info(f"ppe_matrix table unavailable, using defaults: {e}")

        return {}





def _scoped_department(user: Optional[dict], requested: Optional[str]) -> Optional[str]:

    """The department whose matrix applies: an explicit separate-department ask

    (managers only, enforced by requested_department), else the caller's own

    separate-department scope (e.g. a Mining account), else None (company)."""

    asked = requested_department(user, requested)

    if asked:

        return asked

    scope = viewer_scope(user) or {}

    if isinstance(scope, dict) and scope.get("kind") == "department" and scope.get("value") in SEPARATE_DEPARTMENTS:

        return scope.get("value")

    return None





def _effective_matrix(department: Optional[str] = None) -> dict:

    """Company defaults, company overrides, then the department's own rows.

    A department with no rows keeps the company matrix — unknown policy is

    never invented here; views report it explicitly."""

    matrix = dict(PPE_MATRIX_DEFAULTS)

    matrix.update(_matrix_overrides())

    if department:

        try:

            resp = supabase.table("ppe_matrix").select("ppe_type, interval_months").eq(

                "department", department).execute()

            matrix.update({r["ppe_type"]: r["interval_months"] for r in rows(resp)})

        except Exception as e:

            logger.info(f"ppe_matrix department rows unavailable, using company matrix: {e}")

    return matrix





class MatrixEntry(BaseModel):

    ppe_type: str = Field(..., min_length=1)

    interval_months: int = Field(..., ge=0, le=120)   # 0 = no expiry

    # Empty/omitted = company-wide (today's behaviour); a separate department scopes the row and its recalculation.

    department: Optional[str] = Field(default=None, max_length=50)





@router.get("/matrix")

@shared_cached("ppe", LOOKUP_TTL)
async def get_ppe_matrix(department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):

    """Effective matrix for the caller department: defaults, company overrides, then its own rows."""

    return _effective_matrix(_scoped_department(current_user, department))





def _apply_matrix_to_type(ppe_type: str, interval: int, department: Optional[str] = None) -> int:

    """Recalculate expiry = issue_date + interval for every ACTIVE record of this type,

    across all sections by design (a scoped recalc would leave rows stale against the

    same shared matrix; the caller only ever learns counts, never rows).

    overwriting whatever expiry_date is currently stored (including a manually-typed

    one — the matrix is the source of truth once a type's interval is set/changed).

    Returns the number of records updated."""

    query = supabase.table("ppe_records").select("id, issue_date").eq("ppe_type", ppe_type).eq("status", "active")

    if department:

        query = query.eq("department", department)

    recs = query.execute()

    updated = 0

    for r in rows(recs):

        # interval 0 = no expiry → clear the date; otherwise recompute from issue date.

        new_exp = None if interval == 0 else _add_months(r.get("issue_date"), interval)

        if interval == 0 or new_exp:

            supabase.table("ppe_records").update({

                "expiry_date": new_exp,

                "updated_at": datetime.utcnow().isoformat(),

            }).eq("id", r["id"]).execute()

            updated += 1

    return updated





@router.put("/matrix")

async def set_ppe_matrix_entry(entry: MatrixEntry, current_user: dict = Depends(require_role('manager'))):

    """Set (upsert) the interval for one PPE type in one scope, then immediately recalculate expiry

    for every active record of that type so the matrix and stored data never drift

    apart — no separate 'apply' step needed."""

    try:

        dept = (entry.department or "").strip()

        if dept and dept not in SEPARATE_DEPARTMENTS:

            raise HTTPException(status_code=400, detail=f"Matrix scope must be blank (company) or one of {SEPARATE_DEPARTMENTS}")

        supabase.table("ppe_matrix").upsert({

            "ppe_type": entry.ppe_type,

            "interval_months": entry.interval_months,

            "department": dept,

            "updated_at": datetime.utcnow().isoformat(),

        }, on_conflict="ppe_type,department").execute()

    except Exception as e:

        raise server_error(e, "Saving matrix")

    try:

        updated = _apply_matrix_to_type(entry.ppe_type, entry.interval_months, dept or None)

    except Exception as e:

        raise server_error(e, "Matrix saved, but recalculating existing records")

    return {"ppe_type": entry.ppe_type, "interval_months": entry.interval_months, "department": dept or None, "updated": updated}





@router.post("/matrix/{ppe_type}/apply")

async def apply_ppe_matrix(ppe_type: str, department: Optional[str] = Query(None), current_user: dict = Depends(require_role('manager'))):

    """Recalculate expiry for every ACTIVE record of this type against the current

    matrix interval — the manual per-type control (PUT /matrix now does this

    automatically on save, but this stays for re-running it standalone, e.g. after a

    record's issue_date was edited)."""

    dept = _scoped_department(current_user, department)

    overrides = _effective_matrix(dept)

    if ppe_type in overrides:

        interval = overrides[ppe_type]

    elif ppe_type in PPE_MATRIX_DEFAULTS:

        interval = PPE_MATRIX_DEFAULTS[ppe_type]

    else:

        raise HTTPException(status_code=400, detail=f"No interval configured for '{ppe_type}'")

    try:

        updated = _apply_matrix_to_type(ppe_type, interval, dept)

    except Exception as e:

        raise server_error(e, "Recalculating records")

    return {"ppe_type": ppe_type, "interval_months": interval, "department": dept, "updated": updated}





@router.post("/matrix/apply-all")

async def apply_ppe_matrix_all(department: Optional[str] = Query(None), current_user: dict = Depends(require_role('manager'))):

    """Recalculate expiry for every ACTIVE record of every PPE type against the

    current matrix — a one-shot fix for records left stale by a past interval change,

    without clicking 'Recalculate' once per type."""

    dept = _scoped_department(current_user, department)

    matrix = _effective_matrix(dept)

    results = {}

    failed = []

    for ppe_type, interval in matrix.items():

        try:

            results[ppe_type] = _apply_matrix_to_type(ppe_type, interval, dept)

        except Exception as e:

            logger.error(f"Failed recalculating '{ppe_type}': {e}")

            results[ppe_type] = None

            failed.append(ppe_type)

    # `results[type] is None` already distinguished "failed" from "0 records updated"

    # for a caller that reads it carefully, but nothing surfaced it if they only checked

    # the aggregate `total_updated` — `failed` makes it explicit rather than implicit.

    return {"results": results, "total_updated": sum(v for v in results.values() if v), "failed": failed}







@router.get("/requirements")

@shared_cached("ppe", REGISTER_TTL)
async def list_ppe_requirements(department: Optional[str] = Query(None),

                                current_user: dict = Depends(get_current_user)):

    """Size requirements with derived fulfilment, scoped like the register.

    Requirements are planned allocations, never issues: fulfilment is derived
    from active issue records sharing the mine number and PPE type. Unmatched
    rows (no mine number yet) stay visible and are never fulfilled."""

    try:

        asked = requested_department(current_user, department)

        query = supabase.table("ppe_requirements").select("*")

        if asked:

            query = query.eq("department", asked)

        elif viewer_scope(current_user) is None:

            query = exclude_separate_departments(query)

        found = await run_in_threadpool(

            lambda: fetch_all_pages(lambda start, end: query.range(start, end).execute(), extract_rows=rows)

        )

        numbers = sorted({str(row["employee_id"]) for row in found if row.get("employee_id")})

        fulfilled: set[str] = set()

        if numbers:

            records = await run_in_threadpool(

                lambda: fetch_all_pages(

                    lambda start, end: supabase.table("ppe_records").select("employee_id,ppe_type")

                    .eq("status", "active").in_("employee_id", numbers)

                    .range(start, end).execute(),

                    extract_rows=rows)

            )

            fulfilled = {str(row["employee_id"]) for row in records
                         if row.get("ppe_type") == "rainsuit" and row.get("employee_id")}

        return [{**row, "fulfilled": row.get("employee_id") in fulfilled} for row in found]

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error fetching PPE requirements: {str(e)}")

        raise server_error(e, "Loading PPE requirements")


# PPE issue / return / correction events (Mining durable history, batch 3).

#

# The single atomic server write path: every Mining register movement is one

# event row, and the projected ppe_records row is derived from it -- never the

# reverse. Replaying an idempotency_key returns the stored result instead of

# writing twice (the UNIQUE constraint is the backstop, the lookup-first read

# is the fast path). No UPDATE or DELETE traffic is expected here: a wrong

# event is superseded by a later correction event, never edited or removed.

# Writes need a manager role or higher, so miners and readers can neither

# self-issue nor self-approve.

# ---------------------------------------------------------------------------





class PPEEventIn(BaseModel):

    kind: str = Field(..., pattern="^(issue|return|correction)$")

    employee_id: Optional[str] = None
    employee_db_id: Optional[int] = Field(default=None, gt=0)
    size: Optional[str] = None

    ppe_type: str = Field(..., min_length=1)

    # An event always moves at least one item; 0 is rejected, never stored.

    quantity: int = Field(default=1, ge=1)

    issue_date: Optional[date] = None

    expiry_date: Optional[date] = None

    # Return / correction target; replacements link through these, never by name.

    record_id: Optional[int] = None

    predecessor_event_id: Optional[str] = None

    reversed_event_id: Optional[str] = None

    evidence: dict = Field(default_factory=dict)

    idempotency_key: str = Field(..., min_length=1)





def _event_actor(user: dict) -> str:

    user = user or {}

    return user.get("email") or user.get("user_id") or "unknown"





async def _event_issue(entry: PPEEventIn, actor: str, current_user: dict) -> dict:

    person = _resolve_person_or_422(entry.employee_id, entry.employee_db_id)

    scope = viewer_scope(current_user)

    if scope is not None and not person_in_scope(person, scope):

        raise HTTPException(status_code=404, detail="Not found")

    if not entry.issue_date:

        raise HTTPException(status_code=400, detail="An issue needs an issue date.")

    clash = existing_duplicate(supabase, person.get("employee_id"), entry.ppe_type,
                               entry.issue_date.isoformat(), employee_db_id=person.get("id"))

    if clash:

        raise HTTPException(status_code=409, detail=duplicate_message(clash))

    dept = person.get("department") or ""

    interval = _effective_matrix(dept).get(entry.ppe_type, PPE_MATRIX_DEFAULTS.get(entry.ppe_type))

    new_exp = _add_months(entry.issue_date.isoformat(), interval) if interval else None

    data = _stamp_person({

        "ppe_type": entry.ppe_type,

        "issue_date": entry.issue_date.isoformat(),

        "expiry_date": new_exp,

        "status": "active",

        "created_at": datetime.utcnow().isoformat(),

    }, person)

    if entry.size is not None:
        data["size"] = entry.size
    _set_one_size(data, entry.ppe_type)
    continuing = _continuing_record(person, entry.ppe_type)

    if continuing:
        # Same continuing-record rule as a plain issue: fold in, keep the replaced issue as history.
        fold = {k: v for k, v in data.items() if k != "created_at"}
        prior = continuing.get("issue_history")
        fold["issue_history"] = [*(prior if isinstance(prior, list) else []), _history_snapshot(continuing)]
        fold["updated_at"] = datetime.utcnow().isoformat()
        response = supabase.table("ppe_records").update(fold).eq("id", continuing["id"]).execute()
    else:
        data["issue_history"] = []
        response = supabase.table("ppe_records").insert(data).execute()

    created = one_row(response)

    if created is None:

        raise server_error(RuntimeError("Supabase returned no row for the issue"), "Recording the issue")

    convert_dates_to_iso(created)

    return {"record_id": created.get("id"), "employee_id": created.get("employee_id"), "employee_db_id": created.get("employee_db_id"),

            "status": "active", "expiry_date": created.get("expiry_date"), "department": dept,

            "effective_date": entry.issue_date.isoformat(), "section": person.get("section") or ""}





async def _event_return(entry: PPEEventIn, actor: str, current_user: dict) -> dict:

    if entry.record_id is None:

        raise HTTPException(status_code=400, detail="A return needs the record being returned.")

    existing = get_or_404(supabase, "ppe_records", entry.record_id, detail="PPE record not found")

    if viewer_scope(current_user) is not None:

        assert_row_visible(current_user, "ppe_records", existing, supabase,

                           person_ids_for(supabase, current_user), detail="PPE record not found")

    if (existing.get("status") or "active") != "active":

        raise HTTPException(status_code=409, detail="Only an active record can be returned.")

    today = datetime.utcnow().date().isoformat()

    supabase.table("ppe_records").update({

        "status": "returned",

        "returned_date": today,

        "updated_at": datetime.utcnow().isoformat(),

    }).eq("id", entry.record_id).execute()

    return {"record_id": entry.record_id, "status": "returned",

            "employee_id": existing.get("employee_id"), "employee_db_id": existing.get("employee_db_id"), "department": existing.get("department") or "",

            "effective_date": today, "section": existing.get("mine_section") or ""}





async def _event_correction(entry: PPEEventIn, actor: str, current_user: dict) -> dict:

    if entry.record_id is None:

        raise HTTPException(status_code=400, detail="A correction needs the record being corrected.")

    evidence = entry.evidence or {}

    if not str(evidence.get("supervisor") or "").strip() or not str(evidence.get("note") or "").strip():

        raise HTTPException(status_code=400, detail="A correction needs a supervisor and a reason note.")

    existing = get_or_404(supabase, "ppe_records", entry.record_id, detail="PPE record not found")

    if viewer_scope(current_user) is not None:

        assert_row_visible(current_user, "ppe_records", existing, supabase,

                           person_ids_for(supabase, current_user), detail="PPE record not found")

    # A correction can fix the current holding's dates (target "current", the
    # default) or one earlier issue inside the record's history (target
    # "history", by stored index, oldest first). Removing is history-only:
    # a mistaken earlier issue can be taken out, with its snapshot kept in
    # this event's evidence; the current holding is returned/archived instead.
    target = str(evidence.get("target") or "current")

    action = str(evidence.get("action") or "correct")

    if target not in ("current", "history") or action not in ("correct", "remove"):

        raise HTTPException(status_code=400, detail="A correction target must be 'current' or 'history', action 'correct' or 'remove'.")

    if action == "remove" and target != "history":

        raise HTTPException(status_code=400, detail="Only an earlier history issue can be removed; return or archive the current holding instead.")

    supplied: dict = {}

    for field in ("issue_date", "expiry_date"):

        value = getattr(entry, field, None)

        if value is not None:

            supplied[field] = value.isoformat()

    patch: dict = {}

    if target == "history":

        history = existing.get("issue_history")

        history = history if isinstance(history, list) else []

        index = evidence.get("history_index")

        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(history) or not isinstance(history[index], dict):

            raise HTTPException(status_code=400, detail="A history correction needs the earlier issue being corrected.")

        snapshot = history[index]

        if action == "remove":

            before = {"history_index": index, "entry": dict(snapshot)}

            after = {"history_index": index, "entry": None}

            patch = {"issue_history": [*history[:index], *history[index + 1:]]}

        else:

            if not supplied:

                raise HTTPException(status_code=400, detail="Nothing correctable was supplied (issue_date, expiry_date).")

            before = {"history_index": index, **{k: snapshot.get(k) for k in supplied}}

            after = {"history_index": index, **supplied}

            patch = {"issue_history": [*history[:index], {**snapshot, **supplied}, *history[index + 1:]]}

    else:

        if not supplied:

            raise HTTPException(status_code=400, detail="Nothing correctable was supplied (issue_date, expiry_date).")

        before = {k: existing.get(k) for k in supplied}

        after = dict(supplied)

        patch = dict(supplied)

    patch["updated_at"] = datetime.utcnow().isoformat()

    supabase.table("ppe_records").update(patch).eq("id", entry.record_id).execute()

    evidence = {**evidence, "before": before, "after": after}

    effective = entry.issue_date.isoformat() if entry.issue_date else (existing.get("issue_date") or "")

    entry.evidence = evidence

    return {"record_id": entry.record_id, "status": existing.get("status", "active"),

            "updated": sorted(patch.keys()), "employee_id": existing.get("employee_id"),

            "employee_db_id": existing.get("employee_db_id"),

            "department": existing.get("department") or "",

            "effective_date": effective, "section": existing.get("mine_section") or ""}





@router.post("/events")

async def record_ppe_event(entry: PPEEventIn, current_user: dict = Depends(require_role("manager"))):

    """Issue, return or correct a PPE holding in one atomic server write."""

    key = (entry.idempotency_key or "").strip()

    try:

        try:

            prior = supabase.table("ppe_events").select("*").eq("idempotency_key", key).execute()

        except Exception:

            prior = None

        for row in rows(prior) if prior else []:

            return {**(row.get("result") or {}), "duplicate": True, "event_id": row.get("id")}

        actor = _event_actor(current_user)

        if entry.kind == "issue":

            result = await _event_issue(entry, actor, current_user)

        elif entry.kind == "return":

            result = await _event_return(entry, actor, current_user)

        else:

            result = await _event_correction(entry, actor, current_user)

        event = {

            "kind": entry.kind,

            "employee_id": result.get("employee_id") or (
                (entry.employee_id or "").strip().upper() or None if not result.get("employee_db_id") else None
            ),

            "ppe_type": entry.ppe_type,

            "quantity": entry.quantity,

            "department": result.get("department", ""),

            "effective_date": result.get("effective_date"),

            "section": result.get("section", ""),

            "record_id": result.get("record_id"),

            "predecessor_event_id": entry.predecessor_event_id,

            "reversed_event_id": entry.reversed_event_id,

            "idempotency_key": key,

            "evidence": entry.evidence or {},

            "result": result,

            "actor": actor,

        }

        if result.get("employee_db_id") is not None:
            event["employee_db_id"] = result["employee_db_id"]
        created = one_row(supabase.table("ppe_events").insert(event).execute())

        return {**result, "duplicate": False, "event_id": (created or {}).get("id")}

    except HTTPException:

        raise

    except Exception as e:

        text = str(e).lower()

        if "duplicate" in text or "23505" in text or "unique" in text:

            try:

                again = supabase.table("ppe_events").select("*").eq("idempotency_key", key).execute()

                for row in rows(again):

                    return {**(row.get("result") or {}), "duplicate": True, "event_id": row.get("id")}

            except Exception:

                pass

        logger.error(f"Error recording PPE event: {str(e)}")

        raise server_error(e, "Recording the PPE event")





@router.get("/events")

@shared_cached("ppe", REGISTER_TTL)
async def list_ppe_events(employee_id: Optional[str] = Query(None), ppe_type: Optional[str] = Query(None),

                          department: Optional[str] = Query(None),

                          current_user: dict = Depends(get_current_user)):

    """Durable history for the Due / Issue Log / Summary views, scoped like the register."""

    try:

        asked = requested_department(current_user, department)

        query = supabase.table("ppe_events").select("*")

        if employee_id:

            query = query.eq("employee_id", employee_id.strip().upper())

        if ppe_type:

            query = query.eq("ppe_type", ppe_type)

        if asked:

            query = query.eq("department", asked)

        elif viewer_scope(current_user) is None:

            query = exclude_separate_departments(query)

        events = await run_in_threadpool(

            lambda: fetch_all_pages(lambda start, end: query.range(start, end).execute(), extract_rows=rows)

        )

        return events

    except HTTPException:

        raise

    except Exception as e:

        logger.error(f"Error fetching PPE events: {str(e)}")

        raise server_error(e, "Loading PPE history")




