# app/routers/push.py — Web Push subscription endpoints.
# Any signed-in user may subscribe their own device; only admins may read or
# generate the push configuration. The VAPID private key never leaves the
# server (public_config exposes the public half only).
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user, require_role
from app.push_notify import SUBS_TABLE, ensure_config, get_config, public_config
from app.supabase_client import supabase

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/push", tags=["Push"])


class SubscribeBody(BaseModel):
    endpoint: str
    keys: dict


class UnsubscribeBody(BaseModel):
    endpoint: str


class ConfigBody(BaseModel):
    subject: Optional[str] = None


@router.get("/vapid-public-key")
async def vapid_public_key(user: dict = Depends(get_current_user)):
    # ensure_config generates the keypair on first ever use (one write);
    # after that it is a plain read.
    cfg = await run_in_threadpool(lambda: ensure_config(supabase))
    return public_config(cfg)


@router.post("/subscribe")
async def subscribe(body: SubscribeBody, user: dict = Depends(get_current_user)):
    endpoint = (body.endpoint or "").strip()
    p256dh = str((body.keys or {}).get("p256dh") or "")
    auth = str((body.keys or {}).get("auth") or "")
    if not endpoint.startswith("https://") or not p256dh or not auth:
        raise HTTPException(status_code=422, detail="Invalid push subscription.")
    user_id = str(user["user_id"])

    def _upsert():
        existing = (
            supabase.table(SUBS_TABLE).select("id").eq("endpoint", endpoint).limit(1).execute()
        ).data or []
        row = {"user_id": user_id, "endpoint": endpoint, "p256dh": p256dh, "auth": auth}
        if existing:
            supabase.table(SUBS_TABLE).update(row).eq("endpoint", endpoint).execute()
        else:
            supabase.table(SUBS_TABLE).insert(row).execute()

    await run_in_threadpool(_upsert)
    return {"subscribed": True}


@router.delete("/subscribe")
async def unsubscribe(endpoint: str = "", body: Optional[UnsubscribeBody] = None,
                      user: dict = Depends(get_current_user)):
    # The endpoint may arrive as a query parameter (the shared API client's
    # DELETE carries no body) or in a JSON body.
    endpoint = (endpoint or (body.endpoint if body else "") or "").strip()
    if endpoint:
        await run_in_threadpool(
            lambda: supabase.table(SUBS_TABLE).delete()
            .eq("endpoint", endpoint).eq("user_id", str(user["user_id"])).execute()
        )
    return {"subscribed": False}


@router.get("/config")
async def read_config(current_user: dict = Depends(require_role("admin"))):
    cfg = await run_in_threadpool(get_config, supabase)
    return public_config(cfg)


@router.post("/config")
async def write_config(body: ConfigBody, current_user: dict = Depends(require_role("admin"))):
    subject = (body.subject or "").strip() or None
    if subject and not (subject.startswith("mailto:") or subject.startswith("https://")):
        raise HTTPException(status_code=422, detail="Subject must be a mailto: or https: URI.")
    cfg = await run_in_threadpool(lambda: ensure_config(supabase, subject))
    return public_config(cfg)
