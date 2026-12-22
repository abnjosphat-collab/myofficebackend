"""
Notifications Router — durable per-account bell read state.

The bell derives its items from live sources; this store only remembers which
notification ids each account has read, so the unread count and panel survive
new devices and browsers. Writes are idempotent upserts (re-posting an id is a
no-op), and each account keeps only its newest KEEP rows.
"""
from datetime import datetime, timezone
from typing import Optional, cast

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.errors import server_error
from app.supabase_client import supabase

router = APIRouter()

# Retention per account. 500 proved too small (owner audit, 22 Dec 2026): with
# notices/tasks churning ids, older marks fell out of the window while their
# items were still in a backlog, so read items resurrected as unread on other
# devices. The frontend caps its local seen/pending stores at the same 5000 and
# chunks its posts at 500 per request, so the two sides age out together only
# past 5000 marks — far beyond any live backlog.
KEEP = 5000


class ReadMark(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=5000)


def _dedupe(ids: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for i in ids:
        s = str(i).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _prune_ids(rows_desc: list[dict], keep: int = KEEP) -> list[str]:
    """Ids beyond the newest `keep` rows (rows arrive newest-first)."""
    return [str(r["notif_id"]) for r in rows_desc[keep:]]


@router.get("/reads")
async def list_reads(current_user: dict = Depends(get_current_user)):
    try:
        rows = cast(list[dict], (
            supabase.table("notification_reads").select("notif_id")
            .eq("user_id", current_user["user_id"])
            .order("read_at", desc=True).limit(KEEP).execute().data or []
        ))
        return {"ids": [str(r["notif_id"]) for r in rows]}
    except Exception as e:
        raise server_error(e, "Loading your read notifications")


@router.post("/read")
async def mark_reads(body: ReadMark, current_user: dict = Depends(get_current_user)):
    ids = _dedupe(body.ids)
    if not ids:
        return {"saved": 0}
    user_id = current_user["user_id"]
    now = datetime.now(timezone.utc).isoformat()
    try:
        supabase.table("notification_reads").upsert(
            [{"user_id": user_id, "notif_id": i, "read_at": now} for i in ids],
            on_conflict="user_id,notif_id", ignore_duplicates=True,
        ).execute()
        rows = cast(list[dict], (
            supabase.table("notification_reads").select("notif_id")
            .eq("user_id", user_id)
            .order("read_at", desc=True).range(KEEP, KEEP + 10000).execute().data or []
        ))
        stale = _prune_ids(rows, keep=0)
        if stale:
            supabase.table("notification_reads").delete().eq("user_id", user_id).in_("notif_id", stale).execute()
        return {"saved": len(ids)}
    except Exception as e:
        raise server_error(e, "Saving your read notifications")
