# app/routers/cmms.py -- CMMS registers (eMaint Assets, Parts, Contacts,
# Assignments), mounted at /api/cmms. Additive beside the live registers:
# equipment/spares link in through text keys (equipment_id / stock_code),
# contacts are personnel only (cmms_contacts always names an employees row),
# and every list is server-side paged/filtered so the 12k-row parts catalogue
# is never pulled whole into a request or a browser.
from typing import Any, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user, require_role
from app.db_helpers import get_or_404
from app.errors import server_error
from app.scope import apply_list_scope, assert_row_visible, stamp_create, viewer_scope
from app.supabase_client import supabase

router = APIRouter()

PAGE_SIZE_DEFAULT = 25
PAGE_SIZE_MAX = 100
LINK_LIMIT = 50

ASSET_COLUMNS = (
    "id,emaint_number,asset_code,description,asset_type,model_number,manufacturer,"
    "criticality,department,parent_asset_text,parent_asset_id,process_area,"
    "available_status,available_for_service,planned_production_time,drive_size,"
    "equipment_id,section,created_at,updated_at"
)
PART_COLUMNS = (
    "id,emaint_number,part_number,description,unit_of_measure,stock_item,critical,"
    "include_in_reorder,disable_part_adjustments,stocksite,stock_code,section,"
    "created_at,updated_at"
)
CONTACT_COLUMNS = (
    "id,employee_db_id,employee_id,contact_code,emaint_number,calendar,category,"
    "company,created_at,updated_at"
)
ASSIGNMENT_COLUMNS = (
    "id,assignment_number,contact_id,employee_db_id,employee_id,asset_id,"
    "asset_text,work_order_text,starts_at,ends_at,assignment_status,status_code,"
    "created_by_text,updated_by_text,source_created_at,source_updated_at,"
    "created_at,updated_at"
)
SCHEDULED_COLUMNS = (
    "id,emaint_number,description,task_text,type_code,enabled,has_projections,"
    "projection_length,projection_interval,suppression_days,populate_children_assets,"
    "copy_custom_fields,schedule_interval,schedule_interval_amount,is_shadow,"
    "lead_time,align_based_on,start_time,asset_id,asset_text,created_by_text,"
    "updated_by_text,source_created_at,source_updated_at,created_at,updated_at"
)
EMPLOYEE_COLUMNS = (
    "id,employee_id,employee_id_string,first_name,last_name,designation,"
    "department,section,phone,email,archived"
)


def _term(q: str) -> str:
    """Search term stripped of PostgREST filter syntax (same rule as shell search)."""
    cleaned = "".join(c for c in q if c.isalnum() or c in " -")
    return " ".join(cleaned.split()).strip()


def _norm_text(value) -> str:
    """Normalised text for equality matching work order wording across tables."""
    return " ".join(str(value or "").strip().lower().split())


def _page_params(page: int, page_size: int) -> tuple[int, int, int, int]:
    """Normalise paging input to (page, page_size, start, end) inclusive for .range()."""
    page = max(1, page)
    page_size = min(max(1, page_size), PAGE_SIZE_MAX)
    start = (page - 1) * page_size
    return page, page_size, start, start + page_size - 1


def _filtered(table: str, columns: str, user: dict, *, q: str = "", q_cols: tuple[str, ...] = (),
              filters: Optional[dict[str, Any]] = None, count_only: bool = False,
              null_filters: tuple[str, ...] = (), not_null_filters: tuple[str, ...] = ()):
    """One scoped, filtered query builder shared by the count and page reads."""
    if count_only:
        query = supabase.table(table).select("id", count="exact", head=True)
    else:
        query = supabase.table(table).select(columns)
    for col, val in (filters or {}).items():
        if val is not None and val != "":
            query = query.eq(col, val)
    for col in null_filters:
        query = query.is_(col, "null")
    for col in not_null_filters:
        query = query.not_.is_(col, "null")
    term = _term(q)
    if term and q_cols:
        query = query.or_(",".join(f"{c}.ilike.%{term}%" for c in q_cols))
    return apply_list_scope(query, user, table, supabase)


def _paged(table: str, columns: str, user: dict, *, q: str = "", q_cols: tuple[str, ...] = (),
           filters: Optional[dict[str, Any]] = None, order_col: str = "id",
           desc: bool = False, page: int = 1, page_size: int = PAGE_SIZE_DEFAULT,
           null_filters: tuple[str, ...] = (), not_null_filters: tuple[str, ...] = ()) -> dict:
    """Server-side paged list: one head count plus one ranged read, same filters."""
    page, page_size, start, end = _page_params(page, page_size)
    total = _filtered(table, columns, user, q=q, q_cols=q_cols, filters=filters,
                      count_only=True, null_filters=null_filters,
                      not_null_filters=not_null_filters).execute().count or 0
    query = _filtered(table, columns, user, q=q, q_cols=q_cols, filters=filters,
                      null_filters=null_filters, not_null_filters=not_null_filters)
    query = query.order(order_col, desc=desc).order("id", desc=False).range(start, end)
    items = cast(list[dict], query.execute().data or [])
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _visible_row(table: str, row_id: int, user: dict, detail: str) -> dict:
    row = get_or_404(supabase, table, row_id, detail=detail)
    return assert_row_visible(user, table, row, db=supabase, detail=detail)


def _assert_can_edit(table: str, existing: dict, updates: dict, user: dict, detail: str) -> None:
    if viewer_scope(user) is not None:
        assert_row_visible(user, table, {**existing, **updates}, db=supabase, detail=detail)


def _rows(response: Any) -> list[dict]:
    return cast(list[dict], getattr(response, "data", response) or [])


def _link_summaries(table: str, columns: str, col: str, value: Any, user: dict,
                    link_table: str, link_via: str) -> list[dict]:
    """Rows of `table` linked through a link table column, bounded, scope-checked
    first by the caller having asserted the parent row visible."""
    links = _rows(
        supabase.table(link_table).select(link_via).eq(col, value).limit(LINK_LIMIT).execute()
    )
    ids = [r[link_via] for r in links if r.get(link_via) is not None]
    if not ids:
        return []
    query = apply_list_scope(
        supabase.table(table).select(columns).in_("id", ids), user, table, supabase
    )
    return _rows(query.execute())


# --------------------------------------------------------------------------- #
# Payloads
# --------------------------------------------------------------------------- #
class AssetIn(BaseModel):
    asset_code: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    emaint_number: Optional[int] = None
    asset_type: Optional[str] = None
    model_number: Optional[str] = None
    manufacturer: Optional[str] = None
    criticality: Optional[str] = None
    department: Optional[str] = None
    parent_asset_text: Optional[str] = None
    parent_asset_id: Optional[int] = None
    process_area: Optional[str] = None
    available_status: Optional[str] = None
    available_for_service: Optional[bool] = None
    planned_production_time: Optional[str] = None
    drive_size: Optional[str] = None
    equipment_id: Optional[str] = None


class PartIn(BaseModel):
    part_number: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    emaint_number: Optional[int] = None
    unit_of_measure: Optional[str] = None
    stock_item: Optional[bool] = None
    critical: bool = False
    include_in_reorder: bool = False
    disable_part_adjustments: bool = False
    stocksite: Optional[str] = None
    stock_code: Optional[str] = None


class ContactIn(BaseModel):
    employee_db_id: int = Field(..., gt=0)
    contact_code: Optional[str] = None
    emaint_number: Optional[int] = None
    calendar: Optional[str] = None
    category: Optional[str] = None
    company: Optional[str] = None


class AssignmentIn(BaseModel):
    assignment_number: int = Field(..., gt=0)
    contact_id: Optional[int] = None
    asset_id: Optional[int] = None
    asset_text: Optional[str] = None
    work_order_text: Optional[str] = None
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    assignment_status: Optional[str] = None
    status_code: Optional[str] = None


class AssetPartIn(BaseModel):
    part_id: int = Field(..., gt=0)
    quantity: float = Field(1, gt=0)
    note: Optional[str] = None


def _count(table: str, user: dict, filters: Optional[dict[str, Any]] = None) -> int:
    return _filtered(table, "id", user, filters=filters, count_only=True).execute().count or 0


@router.get("/summary")
async def cmms_summary(current_user: dict = Depends(get_current_user)):
    """Headline counts for the CMMS pages, each scoped exactly as its list is."""
    def run() -> dict:
        return {
            "assets": _count("cmms_assets", current_user),
            "parts": _count("cmms_parts", current_user),
            "contacts": _count("cmms_contacts", current_user),
            "assignments": _count("cmms_assignments", current_user),
            "scheduled_work_orders": _count("cmms_scheduled_work_orders", current_user),
            "assignments_without_asset": _count_unlinked_assignments(current_user),
        }

    try:
        return await run_in_threadpool(run)
    except Exception as e:
        raise server_error(e, "Loading CMMS summary")


def _distinct_values(table: str, column: str, user: dict) -> list[str]:
    """Distinct non-blank values of one column, scoped as the list is. The
    asset and assignment registers are small (hundreds), so one paged sweep
    server-side is cheaper than a distinct-values round trip per filter."""
    values: set[str] = set()
    start = 0
    while True:
        query = apply_list_scope(
            supabase.table(table).select(column).order("id", desc=False).range(start, start + 999),
            user, table, supabase,
        )
        rows = _rows(query.execute())
        for row in rows:
            value = row.get(column)
            if value is not None and str(value).strip():
                values.add(str(value))
        if len(rows) < 1000:
            return sorted(values)
        start += 1000


@router.get("/filters")
async def cmms_filters(current_user: dict = Depends(get_current_user)):
    """Filter choices for the CMMS pages, taken from the data itself (the
    eMaint codes and statuses are not a fixed list worth hard-coding)."""
    def run() -> dict:
        return {
            "asset_types": _distinct_values("cmms_assets", "asset_type", current_user),
            "available_statuses": _distinct_values("cmms_assets", "available_status", current_user),
            "departments": _distinct_values("cmms_assets", "department", current_user),
            "criticalities": _distinct_values("cmms_assets", "criticality", current_user),
            "assignment_statuses": _distinct_values("cmms_assignments", "assignment_status", current_user),
        }

    try:
        return await run_in_threadpool(run)
    except Exception as e:
        raise server_error(e, "Loading CMMS filters")


def _count_unlinked_assignments(user: dict) -> int:
    query = apply_list_scope(
        supabase.table("cmms_assignments").select("id", count="exact", head=True).is_("asset_id", "null"),
        user, "cmms_assignments", supabase,
    )
    return query.execute().count or 0


# --------------------------------------------------------------------------- #
# Assets
# --------------------------------------------------------------------------- #
def _asset_list(user: dict, q: str, filters: dict, sort: str, desc: bool, page: int, page_size: int) -> dict:
    orders = {"description": "description", "asset_code": "asset_code", "emaint_number": "emaint_number"}
    return _paged("cmms_assets", ASSET_COLUMNS, user, q=q,
                  q_cols=("asset_code", "description", "model_number", "manufacturer"),
                  filters=filters, order_col=orders.get(sort, "description"),
                  desc=desc, page=page, page_size=page_size)


@router.get("/assets")
async def list_assets(q: str = Query(""), asset_type: Optional[str] = Query(None),
                      available_status: Optional[str] = Query(None),
                      department: Optional[str] = Query(None),
                      criticality: Optional[str] = Query(None),
                      parent_asset_id: Optional[int] = Query(None),
                      sort: str = Query("description"), dir: str = Query("asc"),
                      page: int = Query(1), page_size: int = Query(PAGE_SIZE_DEFAULT),
                      current_user: dict = Depends(get_current_user)):
    """Paged CMMS assets with server-side search and filters."""
    try:
        filters = {"asset_type": asset_type, "available_status": available_status,
                   "department": department, "criticality": criticality,
                   "parent_asset_id": parent_asset_id}
        return await run_in_threadpool(
            _asset_list, current_user, q, filters, sort, dir == "desc", page, page_size
        )
    except Exception as e:
        raise server_error(e, "Loading CMMS assets")


def _asset_detail(row_id: int, user: dict) -> dict:
    row = _visible_row("cmms_assets", row_id, user, "CMMS asset not found")
    children = _rows(
        apply_list_scope(
            supabase.table("cmms_assets")
            .select("id,asset_code,description,asset_type,available_status")
            .eq("parent_asset_id", row_id).order("description", desc=False).limit(LINK_LIMIT),
            user, "cmms_assets", supabase,
        ).execute()
    )
    links = _rows(
        supabase.table("cmms_asset_parts").select("id,part_id,quantity,note")
        .eq("asset_id", row_id).order("id", desc=False).limit(LINK_LIMIT).execute()
    )
    parts = []
    for link in links:
        part = _one_raw("cmms_parts", link["part_id"])
        parts.append({"link_id": link["id"], "quantity": link.get("quantity"),
                      "note": link.get("note"), "part": part})
    assignments = _rows(
        apply_list_scope(
            supabase.table("cmms_assignments").select(ASSIGNMENT_COLUMNS)
            .eq("asset_id", row_id).order("starts_at", desc=True).limit(LINK_LIMIT),
            user, "cmms_assignments", supabase,
        ).execute()
    )
    equipment = None
    if row.get("equipment_id"):
        found = _rows(
            supabase.table("equipment").select("id,equipment_id,name,status,location")
            .eq("equipment_id", row["equipment_id"]).limit(1).execute()
        )
        equipment = found[0] if found else None
    scheduled = _rows(
        apply_list_scope(
            supabase.table("cmms_scheduled_work_orders").select(SCHEDULED_COLUMNS)
            .eq("asset_id", row_id).order("description", desc=False).limit(LINK_LIMIT),
            user, "cmms_scheduled_work_orders", supabase,
        ).execute()
    )
    return {"asset": row, "children": children, "parts": parts,
            "assignments": assignments, "equipment": equipment,
            "scheduled_work_orders": scheduled}


def _one_raw(table: str, row_id: int) -> Optional[dict]:
    found = _rows(supabase.table(table).select("*").eq("id", row_id).limit(1).execute())
    return found[0] if found else None


@router.get("/assets/{asset_id}")
async def get_asset(asset_id: int, current_user: dict = Depends(get_current_user)):
    """One CMMS asset with its children, fitted parts, assignments and live
    equipment link (when matched)."""
    try:
        return await run_in_threadpool(_asset_detail, asset_id, current_user)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading CMMS asset")


@router.post("/assets")
@router.post("/assets/")
async def create_asset(payload: AssetIn, current_user: dict = Depends(get_current_user)):
    """Create a CMMS asset. Asset codes are unique (409 on a clash)."""
    try:
        data = stamp_create(current_user, "cmms_assets",
                            payload.model_dump(exclude_none=True), db=supabase)
        try:
            created = _rows(supabase.table("cmms_assets").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="An asset with this Asset ID already exists")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating CMMS asset")


@router.put("/assets/{asset_id}")
async def update_asset(asset_id: int, payload: AssetIn,
                       current_user: dict = Depends(get_current_user)):
    """Update a CMMS asset (explicit nulls clear fields)."""
    try:
        existing = _visible_row("cmms_assets", asset_id, current_user, "CMMS asset not found")
        data = payload.model_dump(exclude_unset=True)
        _assert_can_edit("cmms_assets", existing, data, current_user, "CMMS asset not found")
        updated = _rows(supabase.table("cmms_assets").update(data).eq("id", asset_id).execute())
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating CMMS asset")


@router.delete("/assets/{asset_id}")
async def delete_asset(asset_id: int, current_user: dict = Depends(require_role("manager"))):
    """Delete a CMMS asset (manager). Fitted-part links cascade; assignments
    keep their work order text with a null asset link."""
    try:
        _visible_row("cmms_assets", asset_id, current_user, "CMMS asset not found")
        supabase.table("cmms_assets").delete().eq("id", asset_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting CMMS asset")


@router.post("/assets/{asset_id}/parts")
async def add_asset_part(asset_id: int, payload: AssetPartIn,
                         current_user: dict = Depends(get_current_user)):
    """Fit a part to an asset (unique pair; 409 when already fitted)."""
    try:
        _visible_row("cmms_assets", asset_id, current_user, "CMMS asset not found")
        _visible_row("cmms_parts", payload.part_id, current_user, "CMMS part not found")
        data = stamp_create(current_user, "cmms_asset_parts",
                            {"asset_id": asset_id, "part_id": payload.part_id,
                             "quantity": payload.quantity, "note": payload.note},
                            db=supabase)
        try:
            created = _rows(supabase.table("cmms_asset_parts").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="This part is already fitted to the asset")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Fitting part to CMMS asset")


@router.put("/assets/{asset_id}/parts/{link_id}")
async def update_asset_part(asset_id: int, link_id: int, payload: AssetPartIn,
                            current_user: dict = Depends(get_current_user)):
    """Change the fitted quantity/note of one asset-part link."""
    try:
        _visible_row("cmms_assets", asset_id, current_user, "CMMS asset not found")
        existing = _visible_row("cmms_asset_parts", link_id, current_user, "Asset part link not found")
        if existing.get("asset_id") != asset_id:
            raise HTTPException(status_code=404, detail="Asset part link not found")
        data = payload.model_dump(exclude_unset=True)
        data.pop("part_id", None)
        updated = _rows(
            supabase.table("cmms_asset_parts").update(data).eq("id", link_id).execute()
        )
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating fitted part")


@router.delete("/assets/{asset_id}/parts/{link_id}")
async def remove_asset_part(asset_id: int, link_id: int,
                            current_user: dict = Depends(require_role("manager"))):
    """Remove one fitted-part link (manager)."""
    try:
        _visible_row("cmms_assets", asset_id, current_user, "CMMS asset not found")
        existing = _visible_row("cmms_asset_parts", link_id, current_user, "Asset part link not found")
        if existing.get("asset_id") != asset_id:
            raise HTTPException(status_code=404, detail="Asset part link not found")
        supabase.table("cmms_asset_parts").delete().eq("id", link_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Removing fitted part")


# --------------------------------------------------------------------------- #
# Parts
# --------------------------------------------------------------------------- #
def _part_list(user: dict, q: str, filters: dict, sort: str, desc: bool, page: int, page_size: int) -> dict:
    orders = {"description": "description", "part_number": "part_number", "emaint_number": "emaint_number"}
    return _paged("cmms_parts", PART_COLUMNS, user, q=q,
                  q_cols=("part_number", "description", "stock_code"),
                  filters=filters, order_col=orders.get(sort, "description"),
                  desc=desc, page=page, page_size=page_size)


@router.get("/parts")
async def list_parts(q: str = Query(""), critical: Optional[bool] = Query(None),
                     stock_item: Optional[bool] = Query(None),
                     sort: str = Query("description"), dir: str = Query("asc"),
                     page: int = Query(1), page_size: int = Query(PAGE_SIZE_DEFAULT),
                     current_user: dict = Depends(get_current_user)):
    """Paged CMMS parts catalogue (server-side; never the whole 12k rows)."""
    try:
        filters = {"critical": critical, "stock_item": stock_item}
        return await run_in_threadpool(
            _part_list, current_user, q, filters, sort, dir == "desc", page, page_size
        )
    except Exception as e:
        raise server_error(e, "Loading CMMS parts")


def _part_detail(row_id: int, user: dict) -> dict:
    row = _visible_row("cmms_parts", row_id, user, "CMMS part not found")
    links = _rows(
        supabase.table("cmms_asset_parts").select("id,asset_id,quantity,note")
        .eq("part_id", row_id).order("id", desc=False).limit(LINK_LIMIT).execute()
    )
    assets = []
    for link in links:
        asset = _one_raw("cmms_assets", link["asset_id"])
        assets.append({"link_id": link["id"], "quantity": link.get("quantity"),
                       "note": link.get("note"), "asset": asset})
    spare = None
    if row.get("stock_code"):
        found = _rows(
            supabase.table("spares")
            .select("id,stock_code,description,current_quantity,unit_of_measure,storage_location")
            .eq("stock_code", row["stock_code"]).limit(1).execute()
        )
        spare = found[0] if found else None
    return {"part": row, "assets": assets, "spare": spare}


@router.get("/parts/{part_id}")
async def get_part(part_id: int, current_user: dict = Depends(get_current_user)):
    """One CMMS part with the assets it is fitted to and its live spares stock
    record (when the part number matches a stock code)."""
    try:
        return await run_in_threadpool(_part_detail, part_id, current_user)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading CMMS part")


@router.post("/parts")
@router.post("/parts/")
async def create_part(payload: PartIn, current_user: dict = Depends(get_current_user)):
    """Create a CMMS part. Part numbers are unique (409 on a clash). The
    catalogue is mine-wide reference data, so its section stays blank/open."""
    try:
        data = stamp_create(current_user, "cmms_parts",
                            payload.model_dump(exclude_none=True), db=supabase)
        data["section"] = ""
        try:
            created = _rows(supabase.table("cmms_parts").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="A part with this part number already exists")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating CMMS part")


@router.put("/parts/{part_id}")
async def update_part(part_id: int, payload: PartIn,
                      current_user: dict = Depends(get_current_user)):
    """Update a CMMS part (explicit nulls clear fields)."""
    try:
        existing = _visible_row("cmms_parts", part_id, current_user, "CMMS part not found")
        data = payload.model_dump(exclude_unset=True)
        _assert_can_edit("cmms_parts", existing, data, current_user, "CMMS part not found")
        updated = _rows(supabase.table("cmms_parts").update(data).eq("id", part_id).execute())
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating CMMS part")


@router.delete("/parts/{part_id}")
async def delete_part(part_id: int, current_user: dict = Depends(require_role("manager"))):
    """Delete a CMMS part (manager). Asset links cascade away with it."""
    try:
        _visible_row("cmms_parts", part_id, current_user, "CMMS part not found")
        supabase.table("cmms_parts").delete().eq("id", part_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting CMMS part")


# --------------------------------------------------------------------------- #
# Contacts (people in the personnel register only)
# --------------------------------------------------------------------------- #
def _employee_of(contact: dict, user: dict) -> Optional[dict]:
    """The live personnel row for a contact, scope-checked as the register is.
    Email/phone/designation are read from here, never copied into cmms_contacts."""
    found = _rows(
        apply_list_scope(
            supabase.table("employees").select(EMPLOYEE_COLUMNS)
            .eq("id", contact.get("employee_db_id")).limit(1),
            user, "employees", supabase,
        ).execute()
    )
    return found[0] if found else None


def _contact_list(user: dict, q: str, page: int, page_size: int) -> dict:
    result = _paged("cmms_contacts", CONTACT_COLUMNS, user, q=q,
                    q_cols=("employee_id", "contact_code", "category", "company"),
                    order_col="id", desc=False, page=page, page_size=page_size)
    for item in result["items"]:
        item["employee"] = _employee_of(item, user)
    return result


@router.get("/contacts")
async def list_contacts(q: str = Query(""), page: int = Query(1),
                        page_size: int = Query(PAGE_SIZE_DEFAULT),
                        current_user: dict = Depends(get_current_user)):
    """Paged CMMS contacts: personnel rows linked to the register, with the
    live employee facts merged into each item."""
    try:
        return await run_in_threadpool(_contact_list, current_user, q, page, page_size)
    except Exception as e:
        raise server_error(e, "Loading CMMS contacts")


def _contact_detail(row_id: int, user: dict) -> dict:
    row = _visible_row("cmms_contacts", row_id, user, "CMMS contact not found")
    assignments = _rows(
        apply_list_scope(
            supabase.table("cmms_assignments").select(ASSIGNMENT_COLUMNS)
            .eq("contact_id", row_id).order("starts_at", desc=True).limit(LINK_LIMIT),
            user, "cmms_assignments", supabase,
        ).execute()
    )
    return {"contact": row, "employee": _employee_of(row, user), "assignments": assignments}


@router.get("/contacts/{contact_id}")
async def get_contact(contact_id: int, current_user: dict = Depends(get_current_user)):
    """One CMMS contact with its personnel facts and assignments."""
    try:
        return await run_in_threadpool(_contact_detail, contact_id, current_user)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading CMMS contact")


def _contact_payload(payload: ContactIn, user: dict) -> dict:
    employee = get_or_404(supabase, "employees", payload.employee_db_id,
                          detail="Personnel record not found")
    assert_row_visible(user, "employees", employee, db=supabase,
                       detail="Personnel record not found")
    data = payload.model_dump(exclude_none=True)
    data["employee_id"] = (
        employee.get("employee_id") or employee.get("employee_id_string") or ""
    )
    return data


@router.post("/contacts")
@router.post("/contacts/")
async def create_contact(payload: ContactIn, current_user: dict = Depends(get_current_user)):
    """Link a personnel-register person as a CMMS contact (409 if already linked).
    There is no free-standing contact: the person must exist in Personnel."""
    try:
        data = stamp_create(current_user, "cmms_contacts",
                            _contact_payload(payload, current_user), db=supabase)
        try:
            created = _rows(supabase.table("cmms_contacts").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="This person already has a CMMS contact")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating CMMS contact")


@router.put("/contacts/{contact_id}")
async def update_contact(contact_id: int, payload: ContactIn,
                         current_user: dict = Depends(get_current_user)):
    """Update a CMMS contact, optionally re-linking it to another person."""
    try:
        existing = _visible_row("cmms_contacts", contact_id, current_user, "CMMS contact not found")
        data = payload.model_dump(exclude_unset=True)
        if data.get("employee_db_id") and data["employee_db_id"] != existing.get("employee_db_id"):
            employee = get_or_404(supabase, "employees", data["employee_db_id"],
                                  detail="Personnel record not found")
            assert_row_visible(current_user, "employees", employee, db=supabase,
                               detail="Personnel record not found")
            data["employee_id"] = (
                employee.get("employee_id") or employee.get("employee_id_string") or ""
            )
        _assert_can_edit("cmms_contacts", existing, data, current_user, "CMMS contact not found")
        updated = _rows(supabase.table("cmms_contacts").update(data).eq("id", contact_id).execute())
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating CMMS contact")


@router.delete("/contacts/{contact_id}")
async def delete_contact(contact_id: int, current_user: dict = Depends(require_role("manager"))):
    """Unlink a CMMS contact (manager). The personnel record is never touched;
    assignments keep their person keys with a null contact link."""
    try:
        _visible_row("cmms_contacts", contact_id, current_user, "CMMS contact not found")
        supabase.table("cmms_contacts").delete().eq("id", contact_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting CMMS contact")


# --------------------------------------------------------------------------- #
# Assignments
# --------------------------------------------------------------------------- #
def _assignment_payload(payload: AssignmentIn, user: dict, *, require_number: bool = True) -> dict:
    data = payload.model_dump(exclude_none=True)
    if not require_number:
        data.pop("assignment_number", None)
    contact_id = data.get("contact_id")
    if contact_id is not None:
        contact = _visible_row("cmms_contacts", contact_id, user, "CMMS contact not found")
        data["employee_db_id"] = contact.get("employee_db_id")
        data["employee_id"] = contact.get("employee_id")
    asset_id = data.get("asset_id")
    if asset_id is not None:
        asset = _visible_row("cmms_assets", asset_id, user, "CMMS asset not found")
        data["asset_text"] = data.get("asset_text") or asset.get("description")
    return data


def _assignment_list(user: dict, q: str, filters: dict, page: int, page_size: int) -> dict:
    return _paged("cmms_assignments", ASSIGNMENT_COLUMNS, user, q=q,
                  q_cols=("work_order_text", "asset_text", "employee_id", "assignment_status"),
                  filters=filters, order_col="starts_at", desc=True,
                  page=page, page_size=page_size)


@router.get("/assignments")
async def list_assignments(q: str = Query(""), assignment_status: Optional[str] = Query(None),
                           asset_id: Optional[int] = Query(None),
                           contact_id: Optional[int] = Query(None),
                           employee_db_id: Optional[int] = Query(None),
                           page: int = Query(1), page_size: int = Query(PAGE_SIZE_DEFAULT),
                           current_user: dict = Depends(get_current_user)):
    """Paged CMMS assignments, newest window first."""
    try:
        filters = {"assignment_status": assignment_status, "asset_id": asset_id,
                   "contact_id": contact_id, "employee_db_id": employee_db_id}
        return await run_in_threadpool(
            _assignment_list, current_user, q, filters, page, page_size
        )
    except Exception as e:
        raise server_error(e, "Loading CMMS assignments")


def _assignment_detail(row_id: int, user: dict) -> dict:
    row = _visible_row("cmms_assignments", row_id, user, "CMMS assignment not found")
    contact = _one_raw("cmms_contacts", row["contact_id"]) if row.get("contact_id") else None
    if contact is not None:
        assert_row_visible(user, "cmms_contacts", contact, db=supabase,
                           detail="CMMS assignment not found")
    asset = _one_raw("cmms_assets", row["asset_id"]) if row.get("asset_id") else None
    if asset is not None:
        assert_row_visible(user, "cmms_assets", asset, db=supabase,
                           detail="CMMS assignment not found")
    employee = None
    if row.get("employee_db_id"):
        employee = _employee_of({"employee_db_id": row["employee_db_id"]}, user)
    wanted = _norm_text(row.get("work_order_text"))
    scheduled_matches: list[dict] = []
    if wanted:
        candidates = _rows(
            apply_list_scope(
                supabase.table("cmms_scheduled_work_orders").select(SCHEDULED_COLUMNS)
                .order("description", desc=False).limit(1000),
                user, "cmms_scheduled_work_orders", supabase,
            ).execute()
        )
        scheduled_matches = [
            r for r in candidates
            if _norm_text(r.get("description")) == wanted or _norm_text(r.get("task_text")) == wanted
        ][:LINK_LIMIT]
    return {"assignment": row, "contact": contact, "asset": asset, "employee": employee,
            "scheduled_work_orders": scheduled_matches}


@router.get("/assignments/{assignment_id}")
async def get_assignment(assignment_id: int, current_user: dict = Depends(get_current_user)):
    """One CMMS assignment with its person, contact and asset (when linked)."""
    try:
        return await run_in_threadpool(_assignment_detail, assignment_id, current_user)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading CMMS assignment")


@router.post("/assignments")
@router.post("/assignments/")
async def create_assignment(payload: AssignmentIn,
                            current_user: dict = Depends(get_current_user)):
    """Create a CMMS assignment. The person is derived from the contact, so an
    assignment always names the same person as its contact does."""
    try:
        data = stamp_create(current_user, "cmms_assignments",
                            _assignment_payload(payload, current_user), db=supabase)
        try:
            created = _rows(supabase.table("cmms_assignments").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="An assignment with this number already exists")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating CMMS assignment")


@router.put("/assignments/{assignment_id}")
async def update_assignment(assignment_id: int, payload: AssignmentIn,
                            current_user: dict = Depends(get_current_user)):
    """Update a CMMS assignment; changing the contact re-derives the person."""
    try:
        existing = _visible_row("cmms_assignments", assignment_id, current_user,
                                "CMMS assignment not found")
        data = _assignment_payload(payload, current_user, require_number=False)
        _assert_can_edit("cmms_assignments", existing, data, current_user,
                         "CMMS assignment not found")
        updated = _rows(
            supabase.table("cmms_assignments").update(data).eq("id", assignment_id).execute()
        )
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating CMMS assignment")


@router.delete("/assignments/{assignment_id}")
async def delete_assignment(assignment_id: int,
                            current_user: dict = Depends(require_role("manager"))):
    """Delete a CMMS assignment (manager)."""
    try:
        _visible_row("cmms_assignments", assignment_id, current_user, "CMMS assignment not found")
        supabase.table("cmms_assignments").delete().eq("id", assignment_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting CMMS assignment")


# --------------------------------------------------------------------------- #
# Scheduled work orders (eMaint PM templates)
# --------------------------------------------------------------------------- #
class ScheduledWoIn(BaseModel):
    emaint_number: int = Field(..., gt=0)
    description: str = Field(..., min_length=1)
    task_text: Optional[str] = None
    type_code: Optional[str] = None
    enabled: bool = True
    has_projections: Optional[bool] = None
    projection_length: Optional[str] = None
    projection_interval: Optional[str] = None
    suppression_days: Optional[str] = None
    populate_children_assets: Optional[bool] = None
    copy_custom_fields: Optional[bool] = None
    schedule_interval: Optional[str] = None
    schedule_interval_amount: Optional[str] = None
    is_shadow: Optional[bool] = None
    lead_time: Optional[str] = None
    align_based_on: Optional[str] = None
    start_time: Optional[str] = None
    asset_id: Optional[int] = None
    asset_text: Optional[str] = None


def _scheduled_payload(payload: ScheduledWoIn, user: dict, *, require_number: bool = True) -> dict:
    data = payload.model_dump(exclude_none=True)
    if not require_number:
        data.pop("emaint_number", None)
    asset_id = data.get("asset_id")
    if asset_id is not None:
        asset = _visible_row("cmms_assets", asset_id, user, "CMMS asset not found")
        data["asset_text"] = data.get("asset_text") or asset.get("description")
    return data


def _scheduled_list(user: dict, q: str, filters: dict, matched: Optional[str],
                    page: int, page_size: int) -> dict:
    null_filters = ("asset_id",) if matched == "false" else ()
    not_null_filters = ("asset_id",) if matched == "true" else ()
    return _paged("cmms_scheduled_work_orders", SCHEDULED_COLUMNS, user, q=q,
                  q_cols=("description", "task_text", "asset_text"),
                  filters=filters, order_col="description", desc=False,
                  page=page, page_size=page_size,
                  null_filters=null_filters, not_null_filters=not_null_filters)


@router.get("/scheduled-work-orders")
async def list_scheduled_work_orders(q: str = Query(""), enabled: Optional[bool] = Query(None),
                                     schedule_interval: Optional[str] = Query(None),
                                     asset_id: Optional[int] = Query(None),
                                     matched: Optional[str] = Query(None),
                                     page: int = Query(1), page_size: int = Query(PAGE_SIZE_DEFAULT),
                                     current_user: dict = Depends(get_current_user)):
    """Paged scheduled work orders. `matched=false/true` filters on whether an
    asset could be matched from the description at import."""
    try:
        filters = {"enabled": enabled, "schedule_interval": schedule_interval, "asset_id": asset_id}
        return await run_in_threadpool(
            _scheduled_list, current_user, q, filters, matched, page, page_size
        )
    except Exception as e:
        raise server_error(e, "Loading scheduled work orders")


def _scheduled_detail(row_id: int, user: dict) -> dict:
    row = _visible_row("cmms_scheduled_work_orders", row_id, user, "Scheduled work order not found")
    asset = _one_raw("cmms_assets", row["asset_id"]) if row.get("asset_id") else None
    if asset is not None:
        assert_row_visible(user, "cmms_assets", asset, db=supabase,
                           detail="Scheduled work order not found")
    wanted = {_norm_text(row.get("description")), _norm_text(row.get("task_text"))} - {""}
    assignments: list[dict] = []
    if wanted:
        candidates = _rows(
            apply_list_scope(
                supabase.table("cmms_assignments").select(ASSIGNMENT_COLUMNS)
                .order("starts_at", desc=True).limit(1000),
                user, "cmms_assignments", supabase,
            ).execute()
        )
        assignments = [
            r for r in candidates if _norm_text(r.get("work_order_text")) in wanted
        ][:LINK_LIMIT]
    return {"scheduled_work_order": row, "asset": asset, "assignments": assignments}


@router.get("/scheduled-work-orders/{swo_id}")
async def get_scheduled_work_order(swo_id: int, current_user: dict = Depends(get_current_user)):
    """One scheduled work order with its matched asset and the assignments
    booked to the same work order wording."""
    try:
        return await run_in_threadpool(_scheduled_detail, swo_id, current_user)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Loading scheduled work order")


@router.post("/scheduled-work-orders")
@router.post("/scheduled-work-orders/")
async def create_scheduled_work_order(payload: ScheduledWoIn,
                                      current_user: dict = Depends(get_current_user)):
    """Create a scheduled work order template (409 on a number clash)."""
    try:
        data = stamp_create(current_user, "cmms_scheduled_work_orders",
                            _scheduled_payload(payload, current_user), db=supabase)
        try:
            created = _rows(supabase.table("cmms_scheduled_work_orders").insert(data).execute())
        except Exception as e:
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                raise HTTPException(status_code=409, detail="A scheduled work order with this number already exists")
            raise
        if not created:
            raise HTTPException(status_code=500, detail="No data returned after insertion")
        return created[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Creating scheduled work order")


@router.put("/scheduled-work-orders/{swo_id}")
async def update_scheduled_work_order(swo_id: int, payload: ScheduledWoIn,
                                      current_user: dict = Depends(get_current_user)):
    """Update a scheduled work order template."""
    try:
        existing = _visible_row("cmms_scheduled_work_orders", swo_id, current_user,
                                "Scheduled work order not found")
        data = _scheduled_payload(payload, current_user, require_number=False)
        _assert_can_edit("cmms_scheduled_work_orders", existing, data, current_user,
                         "Scheduled work order not found")
        updated = _rows(
            supabase.table("cmms_scheduled_work_orders").update(data)
            .eq("id", swo_id).execute()
        )
        if not updated:
            raise HTTPException(status_code=500, detail="No data returned after update")
        return updated[0]
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Updating scheduled work order")


@router.delete("/scheduled-work-orders/{swo_id}")
async def delete_scheduled_work_order(swo_id: int,
                                      current_user: dict = Depends(require_role("manager"))):
    """Delete a scheduled work order template (manager)."""
    try:
        _visible_row("cmms_scheduled_work_orders", swo_id, current_user,
                     "Scheduled work order not found")
        supabase.table("cmms_scheduled_work_orders").delete().eq("id", swo_id).execute()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Deleting scheduled work order")


# --------------------------------------------------------------------------- #
# XLSX exports. Server-side generation over the same scoped/filtered reads as
# the lists, paged through the database in batches so a 12k-row catalogue
# export never becomes 12k rows of JSON to the browser. Bounded by a row cap:
# narrow the filters instead of streaming an unbounded register.
# --------------------------------------------------------------------------- #
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_EXPORT_ROWS = 50000
EXPORT_BATCH = 500


def _yn(value) -> str:
    if value is None:
        return ""
    return "Yes" if value else "No"


def _cell(row: dict, key: str, kind: str = "text"):
    value = row.get(key)
    if kind == "bool":
        return _yn(value)
    if value is None:
        return ""
    return value


def _export_rows(table: str, columns: str, user: dict, *, q: str = "", q_cols: tuple[str, ...] = (),
                 filters: Optional[dict[str, Any]] = None, order_col: str = "id",
                 desc: bool = False, null_filters: tuple[str, ...] = (),
                 not_null_filters: tuple[str, ...] = ()) -> list[dict]:
    """Every row matching the list filters, fetched in bounded batches."""
    total = _filtered(table, columns, user, q=q, q_cols=q_cols, filters=filters,
                      count_only=True, null_filters=null_filters,
                      not_null_filters=not_null_filters).execute().count or 0
    if total > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=413,
            detail=f"The filtered register has {total} rows. Narrow the search or filters to download at most {MAX_EXPORT_ROWS} rows.",
        )
    rows: list[dict] = []
    start = 0
    while start < total:
        query = _filtered(table, columns, user, q=q, q_cols=q_cols, filters=filters,
                          null_filters=null_filters, not_null_filters=not_null_filters)
        query = query.order(order_col, desc=desc).order("id", desc=False).range(
            start, min(start + EXPORT_BATCH, total) - 1
        )
        rows.extend(_rows(query.execute()))
        start += EXPORT_BATCH
    return rows


def _xlsx_bytes(sheet_title: str, headers: list[tuple[str, int]], data_rows: list[list]) -> bytes:
    import io

    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # a fresh Workbook always has one active sheet
    ws.title = sheet_title[:31]
    ws.append([label for label, _width in headers])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.fill = PatternFill("solid", fgColor="233B31")
    for row in data_rows:
        ws.append(row)
    ws.freeze_panes = "A2"
    if data_rows:
        ws.auto_filter.ref = ws.dimensions
    for idx, (_label, width) in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _xlsx_response(filename: str, sheet_title: str, headers: list[tuple[str, int]],
                   data_rows: list[list]):
    from fastapi.responses import StreamingResponse

    import io

    return StreamingResponse(
        io.BytesIO(_xlsx_bytes(sheet_title, headers, data_rows)),
        media_type=XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _by_ids(table: str, columns: str, ids: list[int], user: dict) -> dict[int, dict]:
    """Rows by id in bounded chunks, scope-checked as the table's list is."""
    found: dict[int, dict] = {}
    unique = sorted({i for i in ids if i is not None})
    for i in range(0, len(unique), 200):
        chunk = unique[i:i + 200]
        query = apply_list_scope(
            supabase.table(table).select(columns).in_("id", chunk), user, table, supabase
        )
        for row in _rows(query.execute()):
            found[row["id"]] = row
    return found


ASSET_EXPORT_HEADERS = [
    ("Asset ID", 18), ("Description", 42), ("Type", 10), ("Manufacturer", 20),
    ("Model Number", 18), ("Criticality", 12), ("Department", 18), ("Parent Asset", 28),
    ("Process Area", 13), ("Available Status", 18), ("Available For Service", 16),
    ("Planned Production Time", 18), ("Drive Size", 12), ("Linked Equipment ID", 17),
    ("Section", 14), ("eMaint Number", 14),
]
PART_EXPORT_HEADERS = [
    ("Part Number", 17), ("Description", 46), ("Unit of Measure", 13), ("Stock Item", 12),
    ("Critical", 10), ("Include in Reorder", 15), ("Disable Part Adjustments", 18),
    ("Stock Site", 14), ("Stock Code", 16), ("eMaint Number", 14),
]
CONTACT_EXPORT_HEADERS = [
    ("Mine Number", 14), ("Name", 26), ("Designation", 24), ("Department", 18),
    ("Section", 16), ("Phone", 20), ("Email", 30), ("Contact Code", 14),
    ("CMMS Category", 20), ("Company", 18), ("Calendar", 14), ("eMaint Number", 14),
]
ASSIGNMENT_EXPORT_HEADERS = [
    ("Assignment Number", 16), ("Work Order", 46), ("Asset", 34), ("Person (mine no.)", 16),
    ("Window From", 20), ("Window To", 20), ("Status", 16), ("Status Code", 12),
]
SCHEDULED_EXPORT_HEADERS = [
    ("eMaint Number", 14), ("Description", 46), ("Task", 40), ("Type", 9),
    ("Enabled", 10), ("Interval", 13), ("Interval Amount", 15), ("Asset", 34),
    ("Has Projections", 14), ("Projection", 16), ("Suppression Days", 15),
    ("Populate Child Assets", 16), ("Copy Custom Fields", 15), ("Shadow", 10),
    ("Lead Time", 12), ("Align Based On", 16), ("Start Time", 16),
]


@router.get("/export/assets.xlsx")
async def export_assets(q: str = Query(""), asset_type: Optional[str] = Query(None),
                        available_status: Optional[str] = Query(None),
                        department: Optional[str] = Query(None),
                        criticality: Optional[str] = Query(None),
                        parent_asset_id: Optional[int] = Query(None),
                        current_user: dict = Depends(get_current_user)):
    """Download the filtered CMMS assets as XLSX (same filters as the list)."""
    def run():
        rows = _export_rows(
            "cmms_assets", ASSET_COLUMNS, current_user, q=q,
            q_cols=("asset_code", "description", "model_number", "manufacturer"),
            filters={"asset_type": asset_type, "available_status": available_status,
                     "department": department, "criticality": criticality,
                     "parent_asset_id": parent_asset_id},
            order_col="description",
        )
        data = [[
            _cell(r, "asset_code"), _cell(r, "description"), _cell(r, "asset_type"),
            _cell(r, "manufacturer"), _cell(r, "model_number"), _cell(r, "criticality"),
            _cell(r, "department"), _cell(r, "parent_asset_text"), _cell(r, "process_area"),
            _cell(r, "available_status"), _cell(r, "available_for_service", "bool"),
            _cell(r, "planned_production_time"), _cell(r, "drive_size"),
            _cell(r, "equipment_id"), _cell(r, "section"), _cell(r, "emaint_number", "num"),
        ] for r in rows]
        return _xlsx_response("cmms-assets.xlsx", "Assets", ASSET_EXPORT_HEADERS, data)

    try:
        return await run_in_threadpool(run)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Downloading CMMS assets")


@router.get("/export/parts.xlsx")
async def export_parts(q: str = Query(""), critical: Optional[bool] = Query(None),
                       stock_item: Optional[bool] = Query(None),
                       current_user: dict = Depends(get_current_user)):
    """Download the filtered CMMS parts catalogue as XLSX."""
    def run():
        rows = _export_rows(
            "cmms_parts", PART_COLUMNS, current_user, q=q,
            q_cols=("part_number", "description", "stock_code"),
            filters={"critical": critical, "stock_item": stock_item},
            order_col="description",
        )
        data = [[
            _cell(r, "part_number"), _cell(r, "description"), _cell(r, "unit_of_measure"),
            _cell(r, "stock_item", "bool"), _cell(r, "critical", "bool"),
            _cell(r, "include_in_reorder", "bool"), _cell(r, "disable_part_adjustments", "bool"),
            _cell(r, "stocksite"), _cell(r, "stock_code"), _cell(r, "emaint_number", "num"),
        ] for r in rows]
        return _xlsx_response("cmms-parts.xlsx", "Parts", PART_EXPORT_HEADERS, data)

    try:
        return await run_in_threadpool(run)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Downloading CMMS parts")


@router.get("/export/contacts.xlsx")
async def export_contacts(q: str = Query(""),
                          current_user: dict = Depends(get_current_user)):
    """Download CMMS contacts as XLSX with live personnel facts merged in."""
    def run():
        rows = _export_rows(
            "cmms_contacts", CONTACT_COLUMNS, current_user, q=q,
            q_cols=("employee_id", "contact_code", "category", "company"),
            order_col="id",
        )
        people = _by_ids("employees", EMPLOYEE_COLUMNS,
                         [r["employee_db_id"] for r in rows], current_user)
        data = []
        for r in rows:
            emp = people.get(r["employee_db_id"]) or {}
            name = " ".join(p for p in (emp.get("first_name"), emp.get("last_name")) if p)
            data.append([
                emp.get("employee_id") or r.get("employee_id") or "", name,
                _cell(emp, "designation"), _cell(emp, "department"), _cell(emp, "section"),
                _cell(emp, "phone"), _cell(emp, "email"),
                _cell(r, "contact_code"), _cell(r, "category"), _cell(r, "company"),
                _cell(r, "calendar"), _cell(r, "emaint_number", "num"),
            ])
        return _xlsx_response("cmms-contacts.xlsx", "Contacts", CONTACT_EXPORT_HEADERS, data)

    try:
        return await run_in_threadpool(run)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Downloading CMMS contacts")


@router.get("/export/assignments.xlsx")
async def export_assignments(q: str = Query(""), assignment_status: Optional[str] = Query(None),
                             asset_id: Optional[int] = Query(None),
                             contact_id: Optional[int] = Query(None),
                             employee_db_id: Optional[int] = Query(None),
                             current_user: dict = Depends(get_current_user)):
    """Download the filtered CMMS assignments as XLSX."""
    def run():
        rows = _export_rows(
            "cmms_assignments", ASSIGNMENT_COLUMNS, current_user, q=q,
            q_cols=("work_order_text", "asset_text", "employee_id", "assignment_status"),
            filters={"assignment_status": assignment_status, "asset_id": asset_id,
                     "contact_id": contact_id, "employee_db_id": employee_db_id},
            order_col="starts_at", desc=True,
        )
        assets = _by_ids("cmms_assets", "id,description,asset_code",
                         [r["asset_id"] for r in rows if r.get("asset_id")], current_user)
        data = []
        for r in rows:
            asset = assets.get(r.get("asset_id") or 0)
            data.append([
                _cell(r, "assignment_number", "num"), _cell(r, "work_order_text"),
                (asset.get("description") if asset else "") or _cell(r, "asset_text"),
                _cell(r, "employee_id"), _cell(r, "starts_at"), _cell(r, "ends_at"),
                _cell(r, "assignment_status"), _cell(r, "status_code"),
            ])
        return _xlsx_response("cmms-assignments.xlsx", "Assignments", ASSIGNMENT_EXPORT_HEADERS, data)

    try:
        return await run_in_threadpool(run)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Downloading CMMS assignments")


@router.get("/export/scheduled-work-orders.xlsx")
async def export_scheduled_work_orders(q: str = Query(""), enabled: Optional[bool] = Query(None),
                                       schedule_interval: Optional[str] = Query(None),
                                       asset_id: Optional[int] = Query(None),
                                       matched: Optional[str] = Query(None),
                                       current_user: dict = Depends(get_current_user)):
    """Download the filtered scheduled work orders as XLSX."""
    def run():
        null_filters = ("asset_id",) if matched == "false" else ()
        not_null_filters = ("asset_id",) if matched == "true" else ()
        rows = _export_rows(
            "cmms_scheduled_work_orders", SCHEDULED_COLUMNS, current_user, q=q,
            q_cols=("description", "task_text", "asset_text"),
            filters={"enabled": enabled, "schedule_interval": schedule_interval,
                     "asset_id": asset_id},
            order_col="description",
            null_filters=null_filters, not_null_filters=not_null_filters,
        )
        assets = _by_ids("cmms_assets", "id,description,asset_code",
                         [r["asset_id"] for r in rows if r.get("asset_id")], current_user)
        data = []
        for r in rows:
            asset = assets.get(r.get("asset_id") or 0)
            projection = " ".join(
                p for p in (r.get("projection_length"), r.get("projection_interval")) if p
            )
            data.append([
                _cell(r, "emaint_number", "num"), _cell(r, "description"), _cell(r, "task_text"),
                _cell(r, "type_code"), _cell(r, "enabled", "bool"), _cell(r, "schedule_interval"),
                _cell(r, "schedule_interval_amount"),
                (asset.get("description") if asset else "") or _cell(r, "asset_text"),
                _cell(r, "has_projections", "bool"), projection, _cell(r, "suppression_days"),
                _cell(r, "populate_children_assets", "bool"), _cell(r, "copy_custom_fields", "bool"),
                _cell(r, "is_shadow", "bool"), _cell(r, "lead_time"), _cell(r, "align_based_on"),
                _cell(r, "start_time"),
            ])
        return _xlsx_response("cmms-scheduled-work-orders.xlsx", "Scheduled WOs",
                              SCHEDULED_EXPORT_HEADERS, data)

    try:
        return await run_in_threadpool(run)
    except HTTPException:
        raise
    except Exception as e:
        raise server_error(e, "Downloading scheduled work orders")
