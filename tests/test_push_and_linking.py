"""Push config/sending, admin account-linking enrichment, report targets."""
import base64

import pytest

from app.push_notify import (
    ensure_config,
    generate_vapid_keypair,
    public_config,
    run_push_cycle,
    send_push,
)
from app.routers.admin import enrich_users
from app.routers.settings import validate_report_targets


class Resp:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.op = "select"
        self.payload = None
        self.filters = {}

    def select(self, *a, **k):
        return self
    def update(self, payload):
        self.op = "update"
        self.payload = payload
        return self
    def insert(self, payload):
        self.op = "insert"
        self.payload = payload
        return self
    def delete(self):
        self.op = "delete"
        return self
    def upsert(self, payload):
        self.op = "upsert"
        self.payload = payload
        return self
    def eq(self, col, val):
        self.filters[col] = ("eq", val)
        return self
    def is_(self, col, val):
        self.filters[col] = ("is", val)
        return self
    def in_(self, col, vals):
        self.filters[col] = ("in", list(vals))
        return self
    def gte(self, *a, **k):
        return self
    def lte(self, *a, **k):
        return self
    def ilike(self, *a, **k):
        return self
    def order(self, *a, **k):
        return self
    def limit(self, *a, **k):
        return self
    def range(self, *a, **k):
        return self

    def execute(self):
        rows = self.db.tables.get(self.table, [])
        if self.payload is not None:
            self.db.writes.append((self.table, self.op, self.payload, dict(self.filters)))
        if self.op == "select":
            out = []
            for row in rows:
                keep = True
                for col, (kind, val) in self.filters.items():
                    if kind == "eq" and str(row.get(col)) != str(val):
                        keep = False
                    if kind == "is" and val == "null" and row.get(col) is not None:
                        keep = False
                    if kind == "in" and row.get(col) not in val:
                        keep = False
                if keep:
                    out.append(row)
            return Resp([dict(r) for r in out])
        if self.op == "update" and isinstance(self.payload, dict):
            for row in rows:
                matched = all(
                    str(row.get(col)) == str(val) for col, (kind, val) in self.filters.items() if kind == "eq"
                )
                if matched:
                    row.update(self.payload)
            return Resp(rows)
        if self.op == "delete":
            kept = [
                r for r in rows
                if not all(str(r.get(col)) == str(val) for col, (kind, val) in self.filters.items() if kind == "eq")
            ]
            self.db.tables[self.table] = kept
            return Resp([])
        return Resp(rows)


class FakeDB:
    def __init__(self, tables=None):
        self.tables = tables or {}
        self.writes = []

    def table(self, name):
        return FakeQuery(self, name)


# ─── VAPID config ─────────────────────────────────────────────────────────────

def test_keypair_shape():
    public_key, private_pem = generate_vapid_keypair()
    raw = base64.urlsafe_b64decode(public_key + "=" * (-len(public_key) % 4))
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point
    assert "BEGIN PRIVATE KEY" in private_pem
    other, _ = generate_vapid_keypair()
    assert other != public_key


def test_ensure_config_generates_once_and_never_exposes_private():
    db = FakeDB({"push_config": [{"id": 1, "vapid_public": None, "vapid_private": None,
                                   "subject": "mailto:a@b.c"}]})
    cfg = ensure_config(db)
    first_public = cfg["vapid_public"]
    assert first_public and cfg["vapid_private"]
    cfg2 = ensure_config(db)
    assert cfg2["vapid_public"] == first_public  # stable across calls
    exposed = public_config(cfg2)
    assert "vapid_private" not in exposed and "private" not in str(exposed).lower().replace("vapid_private", "")
    assert exposed["configured"] is True and exposed["publicKey"] == first_public


# ─── Sending ──────────────────────────────────────────────────────────────────

def test_send_push_prunes_dead_endpoints():
    db = FakeDB({"push_subscriptions": [
        {"endpoint": "https://push.example/dead", "p256dh": "p", "auth": "a"},
        {"endpoint": "https://push.example/live", "p256dh": "p", "auth": "a"},
    ]})

    def sender(sub, payload, cfg):
        return 410 if "dead" in sub["endpoint"] else 201

    sent = send_push(db, list(db.tables["push_subscriptions"]), {"title": "t"},
                     cfg={"vapid_private": "x", "subject": "mailto:a@b.c"}, sender=sender)
    assert sent == 1
    assert [s["endpoint"] for s in db.tables["push_subscriptions"]] == ["https://push.example/live"]


def test_run_push_cycle_marks_reminder_pushed():
    db = FakeDB({
        "push_config": [{"id": 1, "vapid_public": "pub", "vapid_private": "priv",
                         "subject": "mailto:a@b.c"}],
        "tasks_events": [{"id": "t1", "title": "Check winder",
                          "reminder_at": "2026-12-26T05:00:00+00:00", "status": "pending",
                          "reminder_pushed_at": None}],
        "user_profiles": [{"id": "m1", "role": "manager"}],
        "push_subscriptions": [{"endpoint": "https://push.example/1", "p256dh": "p",
                                "auth": "a", "user_id": "m1"}],
    })
    seen = []

    def sender(sub, payload, cfg):
        seen.append(payload)
        return 201

    from datetime import datetime, timezone
    pushed = run_push_cycle(db, now=datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc), sender=sender)
    assert pushed == 1
    assert seen and seen[0]["body"] == "Check winder"
    assert db.tables["tasks_events"][0]["reminder_pushed_at"] is not None
    # A second cycle finds nothing unpushed.
    assert run_push_cycle(db, now=datetime(2026, 12, 26, 6, 1, tzinfo=timezone.utc), sender=sender) == 0


# ─── Admin linking enrichment ────────────────────────────────────────────────

EMPLOYEES = [
    {"id": "e1", "email": "clerk@x.z", "first_name": "Jo", "last_name": "Dandira", "designation": "Clerk"},
    {"id": "e2", "email": "", "first_name": "Foreman", "last_name": "Fred", "designation": "Foreman"},
    {"id": "e3", "email": "", "first_name": "Twin", "last_name": "Tom", "designation": "Foreman"},
    {"id": "e4", "email": "", "first_name": "Twin", "last_name": "Tom", "designation": "Clerk"},
]


def test_enrich_by_email_unique_name_and_ambiguity():
    profiles = [
        {"id": "u1", "email": "clerk@x.z", "full_name": "Jo Dandira"},
        {"id": "u2", "email": "fred@x.z", "full_name": "Foreman Fred"},
        {"id": "u3", "email": "tom@x.z", "full_name": "Twin Tom"},
        {"id": "u4", "email": "ghost@x.z", "full_name": "Nobody Here"},
    ]
    out = {p["id"]: p for p in enrich_users(profiles, EMPLOYEES)}
    assert out["u1"]["designation"] == "Clerk"
    assert out["u1"]["signable_levels"] == []  # Clerk signs nothing (owner rule)
    assert out["u1"]["linked_employee_id"] == "e1"
    assert out["u2"]["designation"] == "Foreman" and out["u2"]["signable_levels"] == [1, 2]
    assert out["u2"]["linked_employee_id"] is None  # name match is not a link
    assert out["u3"]["designation"] is None  # ambiguous name never guessed
    assert out["u4"]["designation"] is None and out["u4"]["linked_employee_id"] is None


# ─── Report targets ──────────────────────────────────────────────────────────

ADMIN_USER = {"user_id": "admin-1", "email": "adminofc@example.com", "role": "admin", "scope": None}
PLAIN_USER = {"user_id": "u-plain", "email": "plain@example.com", "role": "user", "scope": None}


# ─── Push router (mounted, real HTTP behaviour) ───────────────────────────────

def _push_client(monkeypatch, store):
    from tests.scope_harness import mount_router
    import app.routers.push as push_router

    return mount_router(monkeypatch, push_router, "", store)


def test_push_subscribe_validates_and_upserts(monkeypatch):
    store = {"push_config": [{"id": 1, "vapid_public": "pub", "vapid_private": "priv",
                               "subject": "mailto:a@b.c"}],
             "push_subscriptions": []}
    client = _push_client(monkeypatch, store)
    client.as_user(PLAIN_USER)
    bad = client.post("/api/push/subscribe", json={"endpoint": "http://x.test/1", "keys": {"p256dh": "p", "auth": "a"}})
    assert bad.status_code == 422
    missing = client.post("/api/push/subscribe", json={"endpoint": "https://x.test/1", "keys": {"p256dh": "", "auth": "a"}})
    assert missing.status_code == 422
    ok = client.post("/api/push/subscribe", json={"endpoint": "https://x.test/1", "keys": {"p256dh": "p", "auth": "a"}})
    assert ok.status_code == 200, ok.text
    assert store["push_subscriptions"][0]["user_id"] == "u-plain"
    # Same endpoint from another account replaces the owner (device moved).
    client.as_user({"user_id": "u-other", "email": "o@x.z", "role": "user", "scope": None})
    assert client.post("/api/push/subscribe", json={"endpoint": "https://x.test/1", "keys": {"p256dh": "p2", "auth": "a2"}}).status_code == 200
    assert len(store["push_subscriptions"]) == 1
    assert store["push_subscriptions"][0]["user_id"] == "u-other"
    assert store["push_subscriptions"][0]["p256dh"] == "p2"


def test_push_unsubscribe_only_removes_own_rows(monkeypatch):
    store = {"push_config": [{"id": 1, "vapid_public": "pub", "vapid_private": "priv",
                               "subject": "mailto:a@b.c"}],
             "push_subscriptions": [{"user_id": "u-plain", "endpoint": "https://x.test/1", "p256dh": "p", "auth": "a"},
                                    {"user_id": "someone-else", "endpoint": "https://x.test/2", "p256dh": "p", "auth": "a"}]}
    client = _push_client(monkeypatch, store)
    client.as_user(PLAIN_USER)
    # Another account's endpoint cannot be removed by this caller.
    assert client.request("DELETE", "/api/push/subscribe?endpoint=https%3A%2F%2Fx.test%2F2").status_code == 200
    assert len(store["push_subscriptions"]) == 2
    assert client.request("DELETE", "/api/push/subscribe?endpoint=https%3A%2F%2Fx.test%2F1").status_code == 200
    assert [s["endpoint"] for s in store["push_subscriptions"]] == ["https://x.test/2"]


def test_push_config_is_admin_only_and_never_exposes_private_key(monkeypatch):
    store = {"push_config": [{"id": 1, "vapid_public": None, "vapid_private": None,
                               "subject": "mailto:a@b.c"}],
             "push_subscriptions": []}
    client = _push_client(monkeypatch, store)
    client.as_user(PLAIN_USER)
    body = client.get("/api/push/vapid-public-key").json()
    assert body["configured"] is True and body["publicKey"]
    assert "private" not in str(body).lower()
    client.as_user(ADMIN_USER)
    cfg = client.get("/api/push/config").json()
    assert cfg["configured"] is True
    assert "vapid_private" not in cfg and "private" not in str(cfg).lower()


# ─── Settings router (mounted) ────────────────────────────────────────────────

def test_report_targets_round_trip_and_admin_gate(monkeypatch):
    from tests.scope_harness import mount_router
    import app.routers.settings as settings_router

    store = {"app_settings": []}
    client = mount_router(monkeypatch, settings_router, "", store)
    client.as_user(PLAIN_USER)
    assert client.get("/api/settings/report-targets").json() == {}
    client.as_user(ADMIN_USER)
    assert client.put("/api/settings/report-targets", json={"recoveryPct": 101}).status_code == 422
    assert client.put("/api/settings/report-targets", json={"nope": 1}).status_code == 422
    saved = client.put("/api/settings/report-targets", json={"mttrHours": 5})
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"mttrHours": 5.0}
    merged = client.put("/api/settings/report-targets", json={"recoveryPct": 88})
    assert merged.json() == {"mttrHours": 5.0, "recoveryPct": 88.0}
    assert client.get("/api/settings/report-targets").json() == {"mttrHours": 5.0, "recoveryPct": 88.0}


# ─── Admin linking (mounted) ──────────────────────────────────────────────────

def _admin_client(monkeypatch, store):
    from tests.scope_harness import mount_router
    import app.routers.admin as admin_router

    client = mount_router(monkeypatch, admin_router, "/api/admin", store)
    client.as_user(ADMIN_USER)
    return client


def _linking_store():
    return {
        "user_profiles": [{"id": "u1", "email": "josphat@work.zw", "full_name": "Josphat Dandira",
                           "role": "user", "is_active": True, "created_at": "2026-01-01", "avatar_url": None}],
        "employees": [{"id": "e1", "email": "", "first_name": "Josphat", "last_name": "Dandira",
                       "designation": "Foreman"}],
    }


def test_admin_link_copies_email_and_reports_levels(monkeypatch):
    store = _linking_store()
    client = _admin_client(monkeypatch, store)
    resp = client.post("/api/admin/users/u1/link-employee", json={"employee_id": "e1"})
    assert resp.status_code == 200, resp.text
    assert store["employees"][0]["email"] == "josphat@work.zw"
    body = resp.json()
    assert body["designation"] == "Foreman"
    assert body["signable_levels"] == [1, 2]
    assert body["linked_employee_id"] == "e1"
    users = client.get("/api/admin/users").json()
    assert users[0]["linked_employee_id"] == "e1"


def test_admin_link_refuses_email_held_by_another_row(monkeypatch):
    store = _linking_store()
    store["employees"].append({"id": "e2", "email": "josphat@work.zw", "first_name": "Other",
                                "last_name": "Person", "designation": "Clerk"})
    client = _admin_client(monkeypatch, store)
    resp = client.post("/api/admin/users/u1/link-employee", json={"employee_id": "e1"})
    assert resp.status_code == 409
    assert store["employees"][0]["email"] == ""  # nothing written


def test_admin_link_unknown_employee_and_unlink(monkeypatch):
    store = _linking_store()
    client = _admin_client(monkeypatch, store)
    assert client.post("/api/admin/users/u1/link-employee", json={"employee_id": "nope"}).status_code == 404
    assert client.post("/api/admin/users/u1/link-employee", json={"employee_id": "e1"}).status_code == 200
    cleared = client.post("/api/admin/users/u1/unlink-employee")
    assert cleared.status_code == 200, cleared.text
    assert store["employees"][0]["email"] is None
    assert cleared.json()["linked_employee_id"] is None


def test_admin_gates_reject_plain_users(monkeypatch):
    """The push-config and report-targets writes are admin-gated. The
    mounted-router harness bypasses dependency gates by design, so the gate
    itself is proven here against the real require_role dependency (the
    same pattern as tests/test_auth.py)."""
    import asyncio

    from fastapi import HTTPException

    import app.auth as auth

    async def _as(user):
        async def _fake(authorization=None):
            return user

        monkeypatch.setattr(auth, "get_current_user", _fake)
        return await auth.require_role("admin")(None)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(_as(PLAIN_USER))
    assert denied.value.status_code == 403
    assert asyncio.run(_as(ADMIN_USER))["role"] == "admin"
    # Super admin sits above admin in ROLE_ORDER, so it passes too.
    assert asyncio.run(_as({**ADMIN_USER, "role": "super_admin"}))["role"] == "super_admin"


def test_validate_report_targets():
    assert validate_report_targets({"mttrHours": 4, "recoveryPct": 92.5}) == {"mttrHours": 4.0, "recoveryPct": 92.5}
    with pytest.raises(ValueError):
        validate_report_targets({"nope": 1})
    with pytest.raises(ValueError):
        validate_report_targets({"recoveryPct": 101})
    with pytest.raises(ValueError):
        validate_report_targets({"mttrHours": "soon"})
    with pytest.raises(ValueError):
        validate_report_targets([1, 2])
