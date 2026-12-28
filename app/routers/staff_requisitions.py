# app/routers/staff_requisitions.py — Staff requisitions (Annoyances).
# Captures the Pickstone Peerless Mine Staff Requisition Form: header, budget
# information lines, requested vacant position lines, justification, and the
# paper sign-off record (H.O.S / H.O.D / H.R.M / G.M with the G.M. decision).
# MyOffice records WHO signed on paper and WHEN, with the signed scan kept in
# Documents; it never generates or impersonates a signature. The backend
# reference (SRF-YYYY-NNNN) is separate from the controlled template's
# document number. Visibility is department-scoped on the header; line rows
# are only ever served inside the header-scoped detail payload.
from datetime import datetime, date
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import get_current_user, require_role
from app.db_helpers import get_or_404
from app.errors import server_error
from app.scope import apply_list_scope, assert_row_visible
from app.supabase_client import supabase, rows, one_row

router = APIRouter()

TABLE = "staff_requisitions"
BUDGET_LINES = "staff_requisition_budget_lines"
REQUESTED_LINES = "staff_requisition_requested_lines"
SIGNATURE_ROLES = ("hos", "hod", "hrm", "gm")
SIGNATURE_FIELDS = ("name", "signed_date", "evidence_ref", "evidence_document_id")
GM_DECISIONS = ("authorised", "not_authorised")


class BudgetLine(BaseModel):
    position: str = ""
    budgeted: Optional[int] = None
    employed: Optional[int] = None
    vacancies: Optional[int] = None


class RequestedLine(BaseModel):
    position: str = ""
    people_count: Optional[int] = None
    job_grade: str = ""
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    on_approved_budget: Optional[bool] = None
    kind: str = ""


class SignatureIn(BaseModel):
    name: str = ""
    signed_date: Optional[str] = None
    evidence_ref: str = ""
    evidence_document_id: Optional[int] = None


class StaffRequisitionCreate(BaseModel):
    request_date: str
    department: str = ""
    cost_centre: str = ""
    justification: str = ""
    signatures: dict = Field(default_factory=dict)
    gm_decision: Optional[str] = None
    budget_lines: List[BudgetLine] = Field(default_factory=list)
    requested_lines: List[RequestedLine] = Field(default_factory=list)


class StaffRequisitionUpdate(BaseModel):
    request_date: Optional[str] = None
    department: Optional[str] = None
    cost_centre: Optional[str] = None
    justification: Optional[str] = None
    status: Optional[str] = None
    gm_decision: Optional[str] = None
    signatures: Optional[dict] = None
    budget_lines: Optional[List[BudgetLine]] = None
    requested_lines: Optional[List[RequestedLine]] = None
    expected_version: Optional[int] = None


def _valid_date(value, label="date"):
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Enter a valid {label}.")


def _count(value, label):
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise HTTPException(status_code=422, detail=f"{label} must be a whole number of people (0 or more), or left blank.")
    return value


def _validate_budget_lines(lines):
    out = []
    for i, line in enumerate(lines or [], start=1):
        position = (line.position or "").strip()
        if not position and line.budgeted is None and line.employed is None and line.vacancies is None:
            continue
        if not position:
            raise HTTPException(status_code=422, detail=f"Budget line {i}: give the position, or clear the row.")
        out.append({
            "position": position,
            "budgeted": _count(line.budgeted, f"Budget line {i} budgeted"),
            "employed": _count(line.employed, f"Budget line {i} employed"),
            "vacancies": _count(line.vacancies, f"Budget line {i} current vacancies"),
        })
    return out


def _validate_requested_lines(lines):
    out = []
    for i, line in enumerate(lines or [], start=1):
        kind = (line.kind or "").strip().upper()
        if kind not in ("", "NR", "AP"):
            raise HTTPException(status_code=422, detail=f"Requested line {i}: N.R / A.P must be N.R, A.P, or left blank.")
        start = _valid_date(line.start_date, f"requested line {i} start date")
        end = _valid_date(line.end_date, f"requested line {i} end date")
        if start and end and end < start:
            raise HTTPException(status_code=422, detail=f"Requested line {i}: the end date is before the start date.")
        people = line.people_count
        if people is not None and (not isinstance(people, int) or isinstance(people, bool) or people < 1):
            raise HTTPException(status_code=422, detail=f"Requested line {i}: number of people must be a positive whole number.")
        position = (line.position or "").strip()
        if not position and people is None and not (line.job_grade or "").strip() and not start and not end:
            continue
        if not position:
            raise HTTPException(status_code=422, detail=f"Requested line {i}: give the position, or clear the row.")
        out.append({
            "position": position,
            "people_count": people,
            "job_grade": (line.job_grade or "").strip(),
            "start_date": start,
            "end_date": end,
            "on_approved_budget": line.on_approved_budget,
            "kind": kind,
        })
    return out


def _signature_columns(signatures, existing=None):
    """Paper sign-off fields. A field already recorded cannot be changed
    (the signed record is preserved); blanks can be filled."""
    out = {}
    for role in SIGNATURE_ROLES:
        raw = (signatures or {}).get(role) or {}
        sig = SignatureIn(**raw) if isinstance(raw, dict) else raw
        for field in SIGNATURE_FIELDS:
            value = getattr(sig, field)
            if field == "signed_date":
                value = _valid_date(value, f"{role.upper()} signed date")
            elif field == "name" or field == "evidence_ref":
                value = (value or "").strip()
            column = f"{role}_{field}"
            if existing is not None and existing.get(column) not in (None, "") and (value or "") != existing.get(column):
                raise HTTPException(status_code=409, detail=f"The {role.upper()} sign-off is already recorded and cannot be changed. It is part of the signed record.")
            if value not in (None, ""):
                out[column] = value
    return out


def _next_ref():
    year = date.today().year
    prefix = f"SRF-{year}-"
    resp = (
        supabase.table(TABLE).select("staff_ref")
        .like("staff_ref", f"{prefix}%")
        .order("staff_ref", desc=True)
        .limit(1)
        .execute()
    )
    top = rows(resp)
    last = 0
    if top:
        try:
            last = int(str(top[0]["staff_ref"]).rsplit("-", 1)[-1])
        except (ValueError, KeyError):
            last = 0
    return f"{prefix}{last + 1:04d}"


def _lines(request_id):
    budget = rows(supabase.table(BUDGET_LINES).select("*").eq("request_id", request_id).order("sort_order").limit(200).execute())
    requested = rows(supabase.table(REQUESTED_LINES).select("*").eq("request_id", request_id).order("sort_order").limit(200).execute())
    return budget, requested


def _detail(row):
    budget, requested = _lines(row["id"])
    return {**row, "budget_lines": budget, "requested_lines": requested}


def _replace_lines(request_id, budget_lines, requested_lines):
    supabase.table(BUDGET_LINES).delete().eq("request_id", request_id).execute()
    supabase.table(REQUESTED_LINES).delete().eq("request_id", request_id).execute()
    if budget_lines:
        supabase.table(BUDGET_LINES).insert([
            {"request_id": request_id, "sort_order": i, **line} for i, line in enumerate(budget_lines)
        ]).execute()
    if requested_lines:
        supabase.table(REQUESTED_LINES).insert([
            {"request_id": request_id, "sort_order": i, **line} for i, line in enumerate(requested_lines)
        ]).execute()


def _issue_errors(row, budget_lines, requested_lines):
    errors = []
    if not row.get("request_date"):
        errors.append("Give the request date.")
    if not (row.get("department") or "").strip():
        errors.append("Give the department.")
    if not requested_lines:
        errors.append("Add at least one requested vacant position.")
    else:
        for i, line in enumerate(requested_lines, start=1):
            if not line.get("people_count"):
                errors.append(f"Requested line {i}: give the number of people requested.")
    if not (row.get("justification") or "").strip():
        errors.append("Give the justification.")
    return errors


@router.get("/")
async def list_staff_requisitions(
    q: Optional[str] = None,
    department: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    decision: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    try:
        query = supabase.table(TABLE).select("*")
        if department:
            query = query.eq("department", department)
        if date_from:
            query = query.gte("request_date", _valid_date(date_from, "from date"))
        if date_to:
            query = query.lte("request_date", _valid_date(date_to, "to date"))
        if status:
            query = query.eq("status", status)
        if decision == "undecided":
            query = query.is_("gm_decision", "null")
        elif decision in GM_DECISIONS:
            query = query.eq("gm_decision", decision)
        query = apply_list_scope(query, current_user, TABLE)
        term = (q or "").strip()
        if term:
            pattern = f"%{term}%"
            ref_hits = rows(query.or_(f"staff_ref.ilike.{pattern},department.ilike.{pattern}").execute())
            by_ref = {r["id"]: r for r in ref_hits}
            line_hits = rows(
                supabase.table(REQUESTED_LINES).select("request_id").ilike("position", pattern).limit(200).execute()
            )
            line_ids = [r["request_id"] for r in line_hits if r.get("request_id") not in by_ref]
            if line_ids:
                more = rows(supabase.table(TABLE).select("*").in_("id", line_ids).execute())
                scoped = {r["id"]: r for r in more}
                merged = {**by_ref, **{r["id"]: r for r in more if r["id"] in scoped}}
                # Scope was applied to the ref/department query; line hits must pass the same gate.
                visible = []
                for r in merged.values():
                    try:
                        assert_row_visible(current_user, TABLE, r)
                        visible.append(r)
                    except HTTPException:
                        continue
                visible.sort(key=lambda r: (r.get("request_date") or "", r.get("id") or 0), reverse=True)
                return visible[offset:offset + limit]
            ref_hits.sort(key=lambda r: (r.get("request_date") or "", r.get("id") or 0), reverse=True)
            return ref_hits[offset:offset + limit]
        result = query.order("request_date", desc=True).order("id", desc=True).range(offset, offset + limit - 1).execute()
        return rows(result)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading staff requisitions")


@router.get("/{request_id}")
async def get_staff_requisition(request_id: int, current_user: dict = Depends(get_current_user)):
    try:
        row = get_or_404(supabase, TABLE, request_id, detail="Staff requisition not found")
        assert_row_visible(current_user, TABLE, row, detail="Staff requisition not found")
        return _detail(row)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading staff requisition")


@router.post("/", status_code=201)
async def create_staff_requisition(body: StaffRequisitionCreate, current_user: dict = Depends(get_current_user)):
    try:
        request_date = _valid_date(body.request_date, "request date")
        if not request_date:
            raise HTTPException(status_code=422, detail="Give the request date.")
        budget_lines = _validate_budget_lines(body.budget_lines)
        requested_lines = _validate_requested_lines(body.requested_lines)
        if body.gm_decision and body.gm_decision not in GM_DECISIONS:
            raise HTTPException(status_code=422, detail="The G.M. choice must be Authorised, Not authorised, or left undecided.")
        now = datetime.utcnow().isoformat()
        data = {
            "staff_ref": _next_ref(),
            "request_date": request_date,
            "department": (body.department or "").strip(),
            "cost_centre": (body.cost_centre or "").strip(),
            "justification": body.justification or "",
            "status": "draft",
            "gm_decision": body.gm_decision,
            "version": 1,
            "created_by": current_user.get("name") or current_user.get("email") or "",
            "created_at": now,
            "updated_at": now,
            **_signature_columns(body.signatures),
        }
        created = one_row(supabase.table(TABLE).insert(data).execute())
        if created is None:
            raise HTTPException(status_code=500, detail="Failed to create staff requisition")
        _replace_lines(created["id"], budget_lines, requested_lines)
        return _detail(created)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating staff requisition")


@router.patch("/{request_id}")
async def update_staff_requisition(request_id: int, body: StaffRequisitionUpdate, current_user: dict = Depends(get_current_user)):
    try:
        existing = get_or_404(supabase, TABLE, request_id, detail="Staff requisition not found")
        assert_row_visible(current_user, TABLE, existing, detail="Staff requisition not found")
        if body.expected_version is not None and body.expected_version != existing.get("version"):
            raise HTTPException(status_code=409, detail="This request changed since you opened it. Reload before saving so nothing is overwritten.")
        updates = body.model_dump(exclude_unset=True)
        budget_lines = _validate_budget_lines(body.budget_lines) if body.budget_lines is not None else None
        requested_lines = _validate_requested_lines(body.requested_lines) if body.requested_lines is not None else None
        data = {}
        if "request_date" in updates:
            request_date = _valid_date(body.request_date, "request date")
            if not request_date:
                raise HTTPException(status_code=422, detail="Give the request date.")
            data["request_date"] = request_date
        for field in ("department", "cost_centre", "justification"):
            if field in updates:
                data[field] = (getattr(body, field) or "").strip() if field != "justification" else (body.justification or "")
        if "gm_decision" in updates:
            if body.gm_decision and body.gm_decision not in GM_DECISIONS:
                raise HTTPException(status_code=422, detail="The G.M. choice must be Authorised, Not authorised, or left undecided.")
            if existing.get("gm_decision") and body.gm_decision != existing["gm_decision"]:
                raise HTTPException(status_code=409, detail="The G.M. decision is already recorded and cannot be changed.")
            data["gm_decision"] = body.gm_decision
        if body.signatures is not None:
            data.update(_signature_columns(body.signatures, existing))
        if "status" in updates:
            if body.status not in ("draft", "issued"):
                raise HTTPException(status_code=422, detail="Status must be draft or issued.")
            if body.status == "issued" and existing.get("status") != "issued":
                current_budget, current_requested = _lines(request_id)
                merged = {**existing, **data}
                errors = _issue_errors(
                    merged,
                    budget_lines if budget_lines is not None else current_budget,
                    requested_lines if requested_lines is not None else current_requested,
                )
                if errors:
                    raise HTTPException(status_code=422, detail=" ".join(errors))
            data["status"] = body.status
        data["version"] = (existing.get("version") or 1) + 1
        data["updated_at"] = datetime.utcnow().isoformat()
        updated = one_row(
            supabase.table(TABLE).update(data).eq("id", request_id)
            .eq("version", existing.get("version")).execute()
        )
        if updated is None:
            raise HTTPException(status_code=409, detail="This request changed since you opened it. Reload before saving so nothing is overwritten.")
        if budget_lines is not None or requested_lines is not None:
            _replace_lines(
                request_id,
                budget_lines if budget_lines is not None else _lines(request_id)[0],
                requested_lines if requested_lines is not None else _lines(request_id)[1],
            )
        return _detail(updated)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating staff requisition")


@router.delete("/{request_id}")
async def delete_staff_requisition(request_id: int, current_user: dict = Depends(require_role('manager'))):
    try:
        existing = get_or_404(supabase, TABLE, request_id, detail="Staff requisition not found")
        assert_row_visible(current_user, TABLE, existing, detail="Staff requisition not found")
        signed = any((existing.get(f"{role}_{field}") or "") for role in SIGNATURE_ROLES for field in ("name", "evidence_ref"))
        if existing.get("status") == "issued" or signed or existing.get("gm_decision"):
            raise HTTPException(status_code=409, detail="An issued or signed request is preserved and cannot be deleted.")
        supabase.table(TABLE).delete().eq("id", request_id).execute()
        return {"success": True, "message": "Staff requisition deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting staff requisition")
