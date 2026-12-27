# app/routers/settings.py — shared, admin-editable app settings.
# Stored in app_settings (key -> jsonb, service-role only). Reads need any
# signed-in account; writes need admin. Report targets live here instead
# of in frontend code so they can be adjusted without a release.
import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.auth import get_current_user, require_role
from app.supabase_client import supabase

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/settings", tags=["Settings"])

TABLE = "app_settings"
REPORT_TARGETS_KEY = "report_targets"

# The numeric targets the CMMS report compares against. Bounds are sanity
# limits only (a percentage target cannot exceed 100; counts stay sane).
REPORT_TARGET_FIELDS: Dict[str, tuple] = {
    "breakdownsPerMonth": (0, 100000),
    "mttrHours": (0, 100000),
    "workOrderCompletionPct": (0, 100),
    "recoveryPct": (0, 100),
    "tonnesPerDay": (0, 1000000),
}


def validate_report_targets(payload: Any) -> Dict[str, float]:
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object of targets.")
    cleaned: Dict[str, float] = {}
    for key, value in payload.items():
        if key not in REPORT_TARGET_FIELDS:
            raise ValueError(f"Unknown report target: {key}")
        low, high = REPORT_TARGET_FIELDS[key]
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number.")
        if not (low <= number <= high):
            raise ValueError(f"{key} must be between {low} and {high}.")
        cleaned[key] = number
    return cleaned


def _read(key: str) -> Any:
    resp = supabase.table(TABLE).select("value").eq("key", key).limit(1).execute()
    rows: list[Any] = list(resp.data or [])
    return rows[0].get("value") if rows else None


@router.get("/report-targets")
async def read_report_targets(user: dict = Depends(get_current_user)):
    value = await run_in_threadpool(_read, REPORT_TARGETS_KEY)
    return value or {}


@router.put("/report-targets")
async def write_report_targets(payload: dict, current_user: dict = Depends(require_role("admin"))):
    try:
        cleaned = validate_report_targets(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    existing = await run_in_threadpool(_read, REPORT_TARGETS_KEY) or {}

    def _save():
        merged = {**existing, **cleaned}
        # Explicit update-or-insert (not upsert): identical result on every
        # client, and the stored row is provably the merged value.
        rows: list[Any] = list(
            supabase.table(TABLE).select("key").eq("key", REPORT_TARGETS_KEY).execute().data or []
        )
        if rows:
            supabase.table(TABLE).update({"value": merged}).eq("key", REPORT_TARGETS_KEY).execute()
        else:
            supabase.table(TABLE).insert({"key": REPORT_TARGETS_KEY, "value": merged}).execute()
        return merged

    return await run_in_threadpool(_save)
