# backend/app/routers/tasks_events.py — manager-only Events & Tasks board: upcoming
# events and to-do items in one list, tagged with task_type. Registered with a
# whole-router require_role("manager") dependency in main.py (same pattern as
# accounting) — every verb, including GET, is manager+ only.
from typing import List, Optional
from fastapi import Depends, HTTPException
from pydantic import BaseModel, field_validator
from app.crud_router import CrudRouter
from app.supabase_client import supabase
from app.auth import get_current_user


def _blank_to_none(value):
    """'' (and whitespace-only) optional date/description fields mean
    "not set". The columns are DATE/TIMESTAMPTZ/TEXT and Postgres rejects
    '' for DATE (22P02), which used to fail the whole save with a generic
    500. Strip it here so every client is safe, not only our form."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


class _BlankToNone(BaseModel):
    @field_validator("description", "event_date", "due_date", "reminder_at", mode="before", check_fields=False)
    @classmethod
    def _strip_blank(cls, value):
        return _blank_to_none(value)


class TaskEventCreate(_BlankToNone):
    title: str
    description: Optional[str] = None
    task_type: str = "task"
    event_date: Optional[str] = None
    due_date: Optional[str] = None
    reminder_at: Optional[str] = None
    responsible_people: Optional[List[str]] = None
    priority: str = "Medium"


class TaskEventUpdate(_BlankToNone):
    title: Optional[str] = None
    description: Optional[str] = None
    task_type: Optional[str] = None
    event_date: Optional[str] = None
    due_date: Optional[str] = None
    reminder_at: Optional[str] = None
    responsible_people: Optional[List[str]] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    completed_by: Optional[str] = None
    completed_at: Optional[str] = None


router = CrudRouter(
    "tasks_events", TaskEventCreate, TaskEventUpdate,
    tags=["Tasks & Events"],
    order_by="event_date",
    filters={"status": "status", "task_type": "task_type"},
    not_found="Task/event not found",
).router


# ─── Due reminders ──────────────────────────────────────────────────────────
# The shell's alarm watcher (components/app-shell/ReminderAlarm.tsx) polls this
# on a short tick while a manager's tab is open. Bounded and cheap: only pending
# items whose reminder time has arrived inside a two-hour catch-up window (plus
# a minute ahead for clock skew), id/title/time only. A database that has not
# run the reminder migration yet answers empty rather than erroring the watcher.

from datetime import datetime, timedelta, timezone


@router.get("/due-reminders", dependencies=[Depends(get_current_user)])
async def due_reminders():
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=2)).isoformat()
    until = (now + timedelta(seconds=60)).isoformat()
    try:
        r = (
            supabase.table("tasks_events")
            .select("id,title,reminder_at,status")
            .eq("status", "pending")
            .gte("reminder_at", since)
            .lte("reminder_at", until)
            .order("reminder_at")
            .limit(20)
            .execute()
        )
    except Exception:
        return []
    return r.data or []


# ─── Progress comments ──────────────────────────────────────────────────────
# An append-only log, not a full editable thread — no PATCH/DELETE on purpose.
# Same "extra endpoints bolted onto the CrudRouter-returned router" technique
# as contractors.py's /jobs sub-resource; this table doesn't fit the generic
# CRUD shape (it's scoped under a parent task_id), so it's hand-written here.

class TaskEventComment(BaseModel):
    author: Optional[str] = None
    text: str


@router.get("/{task_id}/comments", dependencies=[Depends(get_current_user)])
async def list_comments(task_id: int):
    r = (
        supabase.table("tasks_events_comments")
        .select("*")
        .eq("task_id", task_id)
        .order("created_at")
        .execute()
    )
    return r.data or []


@router.post("/{task_id}/comments", dependencies=[Depends(get_current_user)])
async def add_comment(task_id: int, data: TaskEventComment):
    r = (
        supabase.table("tasks_events_comments")
        .insert({**data.model_dump(), "task_id": task_id})
        .execute()
    )
    if not r.data:
        raise HTTPException(status_code=500, detail="Insert failed")
    return r.data[0]
