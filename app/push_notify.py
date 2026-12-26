# app/push_notify.py — Web Push (VAPID) sender + due-reminder scheduler.
#
# The browser subscribes per device (push_subscriptions); the VAPID keypair
# lives server-side only (push_config, service-role table, generated once).
# The scheduler runs inside the API process (lifespan): every minute it
# finds pending task reminders whose time has come and that were never
# pushed, sends one push to every subscribed manager+ device, and stamps
# reminder_pushed_at so each reminder pushes exactly once. Dead
# subscriptions (410/404 from the push service) are pruned.
import asyncio
import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

CONFIG_TABLE = "push_config"
SUBS_TABLE = "push_subscriptions"
MANAGER_ROLES = ("manager", "admin", "super_admin")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def generate_vapid_keypair() -> Tuple[str, str]:
    """A fresh EC P-256 keypair: (public key base64url, private key PEM)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    public_numbers = private_key.public_key().public_numbers()
    public_bytes = b"\x04" + public_numbers.x.to_bytes(32, "big") + public_numbers.y.to_bytes(32, "big")
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return _b64url_encode(public_bytes), private_pem


def get_config(db: Any) -> Dict[str, Any]:
    resp = db.table(CONFIG_TABLE).select("*").eq("id", 1).limit(1).execute()
    rows = resp.data or []
    return rows[0] if rows else {"id": 1, "vapid_public": None, "vapid_private": None,
                                  "subject": "mailto:admin@myoffice.local"}


def ensure_config(db: Any, subject: Optional[str] = None) -> Dict[str, Any]:
    """Return the config, generating the keypair on first use. The private
    key is written once and never returned by any endpoint."""
    cfg = get_config(db)
    updates: Dict[str, Any] = {}
    if not cfg.get("vapid_public") or not cfg.get("vapid_private"):
        public_key, private_pem = generate_vapid_keypair()
        updates["vapid_public"] = public_key
        updates["vapid_private"] = private_pem
    if subject and subject != cfg.get("subject"):
        updates["subject"] = subject
    if updates:
        db.table(CONFIG_TABLE).update({**updates, "updated_at": datetime.now(timezone.utc).isoformat()}) \
            .eq("id", 1).execute()
        cfg = get_config(db)
    return cfg


def public_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """What endpoints may expose — never the private key."""
    return {
        "publicKey": cfg.get("vapid_public"),
        "configured": bool(cfg.get("vapid_public") and cfg.get("vapid_private")),
        "subject": cfg.get("subject"),
    }


def _default_sender(subscription: Dict[str, Any], payload: Dict[str, Any],
                    cfg: Dict[str, Any]) -> int:
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
            },
            data=json.dumps(payload),
            vapid_private_key=cfg["vapid_private"],
            vapid_claims={"sub": cfg.get("subject") or "mailto:admin@myoffice.local"},
            timeout=10,
        )
        return 201
    except WebPushException as exc:
        return int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)


def send_push(db: Any, subscriptions: Iterable[Dict[str, Any]], payload: Dict[str, Any],
              cfg: Optional[Dict[str, Any]] = None,
              sender: Optional[Callable[[Dict[str, Any], Dict[str, Any], Dict[str, Any]], int]] = None) -> int:
    """Send to each subscription; prune endpoints the push service says are
    gone (404/410). Returns how many were accepted."""
    cfg = cfg or get_config(db)
    if not cfg.get("vapid_private"):
        return 0
    send = sender or _default_sender
    sent = 0
    for sub in subscriptions:
        try:
            status = send(sub, payload, cfg)
        except Exception:  # one bad device must not stop the rest
            logger.warning("push send failed for one subscription", exc_info=True)
            continue
        if status in (404, 410):
            try:
                db.table(SUBS_TABLE).delete().eq("endpoint", sub["endpoint"]).execute()
            except Exception:
                logger.warning("push prune failed", exc_info=True)
        elif 200 <= status < 300:
            sent += 1
    return sent


def due_unpushed(db: Any, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).isoformat()
    resp = (
        db.table("tasks_events")
        .select("id,title,reminder_at")
        .eq("status", "pending")
        .is_("reminder_pushed_at", "null")
        .gte("reminder_at", since)
        .lte("reminder_at", now.isoformat())
        .order("reminder_at")
        .limit(20)
        .execute()
    )
    return resp.data or []


def manager_user_ids(db: Any) -> List[str]:
    resp = (
        db.table("user_profiles")
        .select("id,role")
        .in_("role", list(MANAGER_ROLES))
        .execute()
    )
    return [str(r["id"]) for r in (resp.data or []) if r.get("id")]


def subscriptions_for(db: Any, user_ids: List[str]) -> List[Dict[str, Any]]:
    if not user_ids:
        return []
    resp = db.table(SUBS_TABLE).select("endpoint,p256dh,auth").in_("user_id", user_ids).execute()
    return resp.data or []


def run_push_cycle(db: Any, now: Optional[datetime] = None,
                   sender: Optional[Callable] = None) -> int:
    """One scheduler pass. Returns reminders pushed. Safe when the schema
    or config is absent (logs and returns 0)."""
    try:
        cfg = ensure_config(db)
        due = due_unpushed(db, now)
        if not due:
            return 0
        subs = subscriptions_for(db, manager_user_ids(db))
        for item in due:
            payload = {
                "title": "Task reminder",
                "body": str(item.get("title") or "A task reminder is due"),
                "url": "/tasks-events",
                "tag": f"reminder-{item['id']}",
                "reminderId": str(item["id"]),
            }
            if subs:
                send_push(db, subs, payload, cfg=cfg, sender=sender)
            db.table("tasks_events").update(
                {"reminder_pushed_at": (now or datetime.now(timezone.utc)).isoformat()}
            ).eq("id", item["id"]).execute()
        return len(due)
    except Exception:
        logger.warning("push cycle failed (continuing)", exc_info=True)
        return 0


async def push_scheduler(db: Any, interval_seconds: int = 60) -> None:
    """Background loop started from the app lifespan. Never raises."""
    while True:
        try:
            await asyncio.to_thread(run_push_cycle, db)
        except Exception:
            logger.warning("push scheduler tick failed (continuing)", exc_info=True)
        await asyncio.sleep(interval_seconds)
