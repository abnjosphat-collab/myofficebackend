# tests/test_router_smoke_untested.py — smoke tests for the 8 routers that had no
# test file: the auth gate (full app, no token -> 401) plus one happy-path list
# read (mounted router + FakeSupabase + neutered auth). The CrudRouter machinery
# itself is proven by test_crud_router.py; this pins each router's wiring.

import importlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import FakeSupabase

import app.crud_router as cr_mod
from app.auth import get_current_user as real_get_current_user
from main import app as full_app


def _authed_user():
    return {"user_id": "u1", "role": "manager", "email": "t@t"}


def _mounted(mod_name, prefix, monkeypatch, rows):
    """The real router on a bare app, DB faked and auth neutered."""
    mod = importlib.import_module(f"app.routers.{mod_name}")
    store = {"queries": [], "data": rows}
    fake = FakeSupabase(store)
    # The supabase handle is a module global (looked up at call time), so a
    # monkeypatch rewires it. Auth dependencies are bound into each route at
    # registration, so they need dependency_overrides, not a module patch.
    monkeypatch.setattr(mod, "supabase", fake, raising=False)
    monkeypatch.setattr(cr_mod, "supabase", fake, raising=False)
    app = FastAPI()
    app.include_router(mod.router, prefix=prefix)
    app.dependency_overrides[real_get_current_user] = _authed_user
    return TestClient(app)


# module, mount prefix, (gate method, gate path), list rows, expected id in body
ROUTERS = [
    ("competency", "/api/competency",
     [("post", "/api/competency"), ("delete", "/api/competency/1")],
     [{"id": 1, "employee_id": "E1", "employee_name": "Ann", "equipment_type": "Mill", "skill_area": "Ops"}]),
    ("condition_monitoring", "/api/condition-monitoring",
     [("post", "/api/condition-monitoring"), ("delete", "/api/condition-monitoring/1")],
     [{"id": 1, "equipment_name": "Mill", "monitoring_type": "oil", "sampled_date": "2026-01-01"}]),
    ("failure_modes", "/api/failure-modes",
     [("post", "/api/failure-modes"), ("delete", "/api/failure-modes/1")],
     [{"id": 1, "equipment_type": "Mill", "component": "Bearing", "failure_mode": "Wear"}]),
    ("handover", "/api/handover",
     [("post", "/api/handover"), ("delete", "/api/handover/1")],
     [{"id": 1, "handover_date": "2026-01-01", "shift": "day", "outgoing_supervisor": "A"}]),
    ("job_cards", "/api/job-cards",
     [("post", "/api/job-cards"), ("delete", "/api/job-cards/1")],
     [{"id": 1, "job_no": "JC-1", "title": "Fix pump"}]),
    ("production", "/api/production",
     [("post", "/api/production"), ("delete", "/api/production/1")],
     [{"id": 1, "prod_date": "2026-01-01"}]),
    ("ppe_order_list", "/api/ppe-order-list",
     [("post", "/api/ppe-order-list"), ("delete", "/api/ppe-order-list")],
     [{"record_id": "R1", "entry": {"item_name": "Gloves"}, "added_at": "2026-01-01"}]),
    ("saved_quotations", "/api/quotations",
     [("put", "/api/quotations/QT-1"), ("delete", "/api/quotations/QT-1")],
     [{"id": "QT-1", "saved_at": "2026-01-01", "saved_by": "a@b", "draft": {"client": "X"}}]),
]


@pytest.mark.parametrize("mod_name,prefix,gates,rows", ROUTERS, ids=[r[0] for r in ROUTERS])
def test_write_without_token_is_401(mod_name, prefix, gates, rows):
    client = TestClient(full_app)
    for method, path in gates:
        resp = getattr(client, method)(path)
        assert resp.status_code == 401, f"{method.upper()} {path} -> {resp.status_code}"


@pytest.mark.parametrize("mod_name,prefix,gates,rows", ROUTERS, ids=[r[0] for r in ROUTERS])
def test_list_happy_path(mod_name, prefix, gates, rows, monkeypatch):
    client = _mounted(mod_name, prefix, monkeypatch, rows)
    resp = client.get(prefix + "/")
    assert resp.status_code == 200, resp.text[:200]
    body = resp.json()
    assert isinstance(body, list) and len(body) == len(rows)


# ─── Stateful round-trips (mounted router, real create/patch/delete) ─────────
# The smoke tests above prove wiring only. These drive each write path end to
# end against the stateful fake DB: POST persists, GET returns it, PATCH
# edits it, DELETE removes it.

ROUND_TRIPS = [
    # module, prefix, table, create body, patch field, patch value
    ("competency", "/api/competency", "competency_matrix",
     {"employee_id": "E1", "employee_name": "Ann", "equipment_type": "Mill", "skill_area": "Ops"},
     "skill_area", "Electrical"),
    ("condition_monitoring", "/api/condition-monitoring", "condition_monitoring",
     {"equipment_name": "Mill", "monitoring_type": "oil", "sampled_date": "2026-01-01"},
     "monitoring_type", "vibration"),
    ("failure_modes", "/api/failure-modes", "failure_modes",
     {"equipment_type": "Mill", "component": "Bearing", "failure_mode": "Wear"},
     "component", "Gearbox"),
    ("handover", "/api/handover", "shift_handovers",
     {"handover_date": "2026-01-01", "shift": "day", "outgoing_supervisor": "A"},
     "section", "Electrical"),  # shift/outgoing are identity fields: not in HandoverUpdate
    ("job_cards", "/api/job-cards", "job_cards",
     {"job_no": "JC-1", "title": "Fix pump"}, "title", "Fix pump (revised)"),
    ("production", "/api/production", "production_data",
     {"prod_date": "2026-01-01"}, "tonnes_milled", 42),
    ("drivers", "/api/drivers", "drivers",
     {"full_name": "Ray Driver"}, "full_name", "Raymond Driver"),
    ("leave_plans", "/api/leave-plans", "leave_plans",
     {"employee_id": "C1", "employee_name": "Ann", "date_from": "2026-02-01", "date_to": "2026-02-05"},
     "employee_name", "Anna"),
    ("vehicles", "/api/vehicles", "vehicles",
     {"fleet_number": "P09", "vehicle_type": "Open truck"}, "plate", "AA 1234"),
]


@pytest.mark.parametrize(
    "mod_name,prefix,table,body,patch_field,patch_value",
    ROUND_TRIPS,
    ids=[c[0] for c in ROUND_TRIPS],
)
def test_crud_round_trip(mod_name, prefix, table, body, patch_field, patch_value, monkeypatch):
    from tests.scope_harness import UNSCOPED, mount_router

    mod = importlib.import_module(f"app.routers.{mod_name}")
    store = {table: []}
    client = mount_router(monkeypatch, mod, prefix, store)
    client.as_user(UNSCOPED)

    created = client.post(prefix, json=body)
    assert created.status_code == 200, created.text[:300]
    assert len(store[table]) == 1
    # The fake DB does not mint ids; stand in for the database sequence.
    store[table][0]["id"] = 41

    listed = client.get(prefix).json()
    assert len(listed) == 1

    patched = client.patch(f"{prefix}/41", json={patch_field: patch_value})
    assert patched.status_code == 200, patched.text[:300]
    assert store[table][0][patch_field] == patch_value

    deleted = client.delete(f"{prefix}/41")
    assert deleted.status_code == 200, deleted.text[:300]
    assert store[table] == []
    assert client.get(prefix).json() == []


def test_ppe_order_list_add_and_remove_round_trip(monkeypatch):
    from tests.scope_harness import UNSCOPED, mount_router

    mod = importlib.import_module("app.routers.ppe_order_list")
    store = {"ppe_order_list": []}
    client = mount_router(monkeypatch, mod, "/api/ppe-order-list", store)
    client.as_user(UNSCOPED)
    added = client.post("/api/ppe-order-list", json={"entries": [{"record_id": "101", "item_name": "Gloves"}]})
    assert added.status_code == 200, added.text[:300]
    assert added.json().get("added", 0) >= 1
    assert len(store["ppe_order_list"]) == 1
    assert len(client.get("/api/ppe-order-list").json()) == 1
    removed = client.post("/api/ppe-order-list/remove", json={"record_ids": ["101"]})
    assert removed.status_code == 200, removed.text[:300]
    assert store["ppe_order_list"] == []


def test_saved_quotations_put_get_delete_round_trip(monkeypatch):
    from tests.scope_harness import UNSCOPED, mount_router

    mod = importlib.import_module("app.routers.saved_quotations")
    store = {"saved_quotations": []}
    client = mount_router(monkeypatch, mod, "/api/quotations", store)
    client.as_user(UNSCOPED)
    saved = client.put("/api/quotations/QT-9", json={"draft": {"client": "Y"}})
    assert saved.status_code == 200, saved.text[:300]
    listed = client.get("/api/quotations").json()
    assert any(str(r.get("id")) == "QT-9" for r in listed)
    deleted = client.delete("/api/quotations/QT-9")
    assert deleted.status_code == 200, deleted.text[:300]
    assert not any(str(r.get("id")) == "QT-9" for r in client.get("/api/quotations").json())


def test_notification_reads_round_trip(monkeypatch):
    from tests.scope_harness import UNSCOPED, mount_router

    mod = importlib.import_module("app.routers.notifications")
    store = {}
    client = mount_router(monkeypatch, mod, "/api/notifications", store)
    client.as_user(UNSCOPED)
    marked = client.post("/api/notifications/read", json={"ids": ["n1", "n2"]})
    assert marked.status_code == 200, marked.text[:300]
    reads = client.get("/api/notifications/reads").json()
    assert {"n1", "n2"} <= set(reads.get("ids") or [])
