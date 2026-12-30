"""PPE order list — the shared list of due or expiring PPE items someone has flagged to order.

It used to live in one browser's localStorage, so a colleague on another computer never saw it and clearing the browser
lost it. Each line is stored as the page builds it (`entry`, JSON) under the PPE record it is for (`record_id`), so adding
the same record twice never doubles a quantity: adding is idempotent.

Table: `ppe_order_list` (see supabase_migration_shared_lists.sql).
"""
import logging
import re
from typing import Any, List, Literal, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user
from app.db_helpers import fetch_all_pages
from app.supabase_client import supabase
from app.errors import server_error
from app.scope import assert_row_visible, filter_rows, person_ids_for, row_visible, unscoped_separate_filter, viewer_scope

logger = logging.getLogger(__name__)
router = APIRouter()

TABLE = "ppe_order_list"
MAX_LINES_PER_REQUEST = 500


class OrderLine(BaseModel):
    """One line on the shared list. Old rows may lack the newer fields; reads pass them through untouched."""

    record_id: str = Field(..., min_length=1)
    employee_id: str = ""
    employee_name: str = ""
    ppe_type: str = ""
    item_name: str = ""
    size: str = ""
    expiry_date: str | None = None
    added_at: str | None = None
    kind: Literal["line", "free", "excluded"] = "line"
    source: Literal["manual"] = "manual"
    qty: int = Field(default=1, ge=1)
    note: str = ""
    # The ordering section (Electrical, Mechanical, ...). Only free lines need it stored: a person's line takes the
    # person's current section from the register on the page, so a section move is never stale on the list.
    section: str = Field(default="", max_length=60)
    # Lifecycle stamps (21 Dec 2026): ordered_at when the line was actually ordered from stores/supplier,
    # slip_id/slipped_at once it went onto a generated collection slip (taken to stores to collect),
    # issued_at when it was handed to its person, and issued_slip_id/issued_slipped_at once it went onto
    # the separate issued slip. Absent on pre-existing and unstamped lines; an empty string clears a stamp.
    ordered_at: Optional[str] = None
    issued_at: Optional[str] = None
    slip_id: Optional[str] = None
    slipped_at: Optional[str] = None
    issued_slip_id: Optional[str] = None
    issued_slipped_at: Optional[str] = None
    # Slip archiving (30 Dec 2026): archived_at when the line's finished collection slip was archived off the
    # Ordered list, issued_archived_at likewise for its issued slip. Archived slips hide behind a toggle and
    # stay printable; unarchiving clears the stamp. Absent on lines never archived.
    archived_at: Optional[str] = None
    issued_archived_at: Optional[str] = None
    # Follow-up chase (23 Dec 2026): the clerk flagged this line to check the person actually got the item.
    # Cleared on the server whenever the line is stamped issued; unticking patches it back to false.
    follow_up: bool = False


class AddLines(BaseModel):
    entries: List[OrderLine] = Field(..., max_length=MAX_LINES_PER_REQUEST)


# Order-list ids: a record id, an exclusion (x:<record id>:<expiry at the time>), or a free line (free:<uuid>).
RECORD_ID_RE = re.compile(r"^(x:\d+:.*|free:[0-9a-f-]+|\d+)$")


def _check_record_ids(entries: list[OrderLine]) -> None:
    bad = [e.record_id for e in entries if not RECORD_ID_RE.match(e.record_id)]
    if bad:
        raise HTTPException(status_code=422, detail=f"These are not order-list ids: {', '.join(bad)}.")


class PatchLine(BaseModel):
    qty: int | None = Field(default=None, ge=1)
    size: str | None = None
    note: str | None = None
    kind: Literal["line"] | None = None
    source: Literal["manual"] | None = None
    ordered_at: str | None = None
    issued_at: str | None = None
    slip_id: str | None = None
    slipped_at: str | None = None
    issued_slip_id: str | None = None
    issued_slipped_at: str | None = None
    archived_at: str | None = None
    issued_archived_at: str | None = None
    follow_up: bool | None = None


@router.patch("/{record_id}")
async def update_order_line(record_id: str, body: PatchLine, department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    """Change a line's quantity, size or note. Kind/source only graduate a legacy line (stored without kind);
    anything else is refused. Read-modify-write with no guard: simultaneous edits last-write-wins."""
    try:
        found = await run_in_threadpool(
            lambda: supabase.table(TABLE).select("*").eq("record_id", record_id).execute()
        )
    except Exception as e:
        logger.error(f"update_order_line read error: {e}")
        raise server_error(e, "Reading order line")
    rows = found.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="That order line is not on the list.")
    if viewer_scope(current_user) is None:
        # Unscoped: a Mining line is not on your list without ?department=Mining.
        rows = unscoped_separate_filter(supabase, current_user, department, rows, _line_person)
        if not rows:
            raise HTTPException(status_code=404, detail="That order line is not on the list.")
    first = rows[0] if isinstance(rows[0], dict) else {}
    if viewer_scope(current_user) is not None:
        assert_row_visible(current_user, TABLE, first, supabase,
                           person_ids_for(supabase, current_user),
                           detail="That order line is not on the list.")
    entry = first.get("entry")
    stored = dict(entry) if isinstance(entry, dict) else {}
    patch = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if ("kind" in patch or "source" in patch) and ("kind" in stored or "source" in stored):
        raise HTTPException(status_code=400, detail="A line's kind and source cannot change.")
    merged = {**stored, **patch}
    try:
        await run_in_threadpool(
            lambda: supabase.table(TABLE).update({"entry": merged}).eq("record_id", record_id).execute()
        )
    except Exception as e:
        logger.error(f"update_order_line write error: {e}")
        raise server_error(e, "Updating order line")
    return _entry_of({"record_id": record_id, "entry": merged, "added_at": first.get("added_at")})


class RemoveLines(BaseModel):
    record_ids: List[str] = Field(..., max_length=MAX_LINES_PER_REQUEST)


class StampLines(BaseModel):
    record_ids: List[str] = Field(..., max_length=MAX_LINES_PER_REQUEST)
    ordered_at: Optional[str] = None
    issued_at: Optional[str] = None
    slip_id: Optional[str] = None
    slipped_at: Optional[str] = None
    issued_slip_id: Optional[str] = None
    issued_slipped_at: Optional[str] = None
    archived_at: Optional[str] = None
    issued_archived_at: Optional[str] = None


@router.post("/stamp")
async def stamp_order_lines(body: StampLines, department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    """Stamp lifecycle marks (ordered / issued / collection slip) onto the named lines.

    Only the stamps actually sent are applied; an empty string clears that stamp (un-ordering a line).
    Lines outside the caller's slice are left alone, scoped exactly as removal scopes them."""
    stamps = {k: v for k, v in body.model_dump(exclude={"record_ids"}).items() if v is not None}
    if stamps.get("issued_at"):
        # Handed over: nobody needs chasing for this line any more.
        stamps["follow_up"] = False
    if not body.record_ids or not stamps:
        return {"stamped": 0}
    try:
        found = await run_in_threadpool(
            lambda: supabase.table(TABLE).select("*").in_("record_id", body.record_ids).execute()
        )
        rows = cast("list[dict]", found.data or [])
        if viewer_scope(current_user) is None:
            rows = unscoped_separate_filter(supabase, current_user, department, rows, _line_person)
        else:
            person_ids = person_ids_for(supabase, current_user)
            rows = [r for r in rows if row_visible(current_user, TABLE, r, supabase, person_ids)]
        stamped = 0
        for row in rows:
            entry = row.get("entry") if isinstance(row, dict) else None
            merged = {**(entry if isinstance(entry, dict) else {}), **stamps}
            await run_in_threadpool(
                lambda rid=row.get("record_id"), m=merged: supabase.table(TABLE).update({"entry": m}).eq("record_id", rid).execute()
            )
            stamped += 1
    except Exception as e:
        logger.error(f"stamp_order_lines error: {e}")
        raise server_error(e, "Stamping order lines")
    return {"stamped": stamped}


def _line_person(row: dict) -> Any:
    """The register id on an order line (inside its JSON entry). Non-dict
    rows or entries have no person: they stay Engineering (never hidden by
    default, never in a separate-department slice)."""
    entry = row.get("entry") if isinstance(row, dict) else None
    return entry.get("employee_id") if isinstance(entry, dict) else None


def _entry_of(row: dict[str, Any]) -> dict[str, Any]:
    """The line as the page wants it: the stored entry, with the time it was added."""
    entry = dict(row.get("entry") or {})
    entry["record_id"] = row.get("record_id", entry.get("record_id"))
    entry["added_at"] = entry.get("added_at") or row.get("added_at")
    return entry


@router.get("")
@router.get("/")
async def list_order_lines(department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    try:
        data = await run_in_threadpool(lambda: fetch_all_pages(
            lambda start, end: supabase.table(TABLE).select("*").order("added_at", desc=False).order("record_id").range(start, end).execute()
        ))
    except Exception as e:
        logger.error(f"list_order_lines error: {e}")
        raise server_error(e, "Loading order lines")
    if viewer_scope(current_user) is not None:
        data = filter_rows(current_user, TABLE, data, supabase, person_ids_for(supabase, current_user))
    else:
        # Unscoped: Mining people's lines stay out unless ?department=Mining.
        data = unscoped_separate_filter(supabase, current_user, department, data, _line_person)
    return [_entry_of(row) for row in data]


@router.post("")
@router.post("/")
async def add_order_lines(body: AddLines, current_user: dict = Depends(get_current_user)):
    """Add lines; a line whose record is already on the list is left as it is (never doubled)."""
    if not body.entries:
        return {"added": 0}
    _check_record_ids(body.entries)
    if viewer_scope(current_user) is not None:
        person_ids = person_ids_for(supabase, current_user)
        for e in body.entries:
            if not row_visible(current_user, TABLE, {"entry": e.model_dump()}, supabase, person_ids):
                raise HTTPException(status_code=404, detail="Not found")
    who = current_user.get("email") or current_user.get("user_id") or ""
    payload = [{"record_id": e.record_id, "entry": e.model_dump(exclude_none=True), "added_by": who} for e in body.entries]
    try:
        result = await run_in_threadpool(lambda: supabase.table(TABLE).upsert(payload, on_conflict="record_id", ignore_duplicates=True).execute())
    except Exception as e:
        logger.error(f"add_order_lines error: {e}")
        raise server_error(e, "Creating order lines")
    return {"added": len(result.data or [])}


@router.post("/remove")
async def remove_order_lines(body: RemoveLines, department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    """Remove the lines for these records (a line that is not there is not an error: the list already says what was asked)."""
    if not body.record_ids:
        return {"ok": True}
    try:
        doomed = list(body.record_ids)
        if viewer_scope(current_user) is None:
            # Unscoped: only your own slice is removable (Mining lines need
            # ?department=Mining). A line that is not there is not an error.
            unscoped_found = await run_in_threadpool(
                lambda: supabase.table(TABLE).select("*").in_("record_id", body.record_ids).execute()
            )
            doomed = [r.get("record_id") for r in unscoped_separate_filter(
                supabase, current_user, department,
                cast("list[dict]", unscoped_found.data or []), _line_person)]
        if viewer_scope(current_user) is not None:
            found = await run_in_threadpool(
                lambda: supabase.table(TABLE).select("*").in_("record_id", body.record_ids).execute()
            )
            person_ids = person_ids_for(supabase, current_user)
            found_rows = cast("list[dict]", found.data or [])
            doomed = [r.get("record_id") for r in found_rows
                      if row_visible(current_user, TABLE, r, supabase, person_ids)]
        if doomed:
            await run_in_threadpool(lambda: supabase.table(TABLE).delete().in_("record_id", doomed).execute())
    except Exception as e:
        logger.error(f"remove_order_lines error: {e}")
        raise server_error(e, "Deleting order lines")
    return {"ok": True}


@router.delete("")
@router.delete("/")
async def clear_order_list(department: Optional[str] = Query(None), current_user: dict = Depends(get_current_user)):
    """Empty the whole list (after the order has been placed) — a scoped clear
    empties the viewer's slice, never anyone else's lines."""
    try:
        if viewer_scope(current_user) is None:
            everything = await run_in_threadpool(lambda: fetch_all_pages(
                lambda start, end: supabase.table(TABLE).select("*").range(start, end).execute()
            ))
            # Unscoped: empty your own slice only (Mining lines need ?department=Mining).
            visible = unscoped_separate_filter(supabase, current_user, department, everything, _line_person)
            doomed = [r.get("record_id") for r in visible]
            if doomed:
                await run_in_threadpool(lambda: supabase.table(TABLE).delete().in_("record_id", doomed).execute())
        else:
            data = await run_in_threadpool(lambda: fetch_all_pages(
                lambda start, end: supabase.table(TABLE).select("*").range(start, end).execute()
            ))
            person_ids = person_ids_for(supabase, current_user)
            doomed = [r.get("record_id") for r in data
                      if row_visible(current_user, TABLE, r, supabase, person_ids)]
            if doomed:
                await run_in_threadpool(lambda: supabase.table(TABLE).delete().in_("record_id", doomed).execute())
    except Exception as e:
        logger.error(f"clear_order_list error: {e}")
        raise server_error(e, "Clearing order list")
    return {"ok": True}
