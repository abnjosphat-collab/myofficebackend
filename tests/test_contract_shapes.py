# tests/test_contract_shapes.py — FE<->BE NEC contract, backend half (F-8).
#
# Serves a small synthetic fixture through the REAL FastAPI routes (employees,
# timesheets, leaves, overtime, standby) with the in-memory Supabase-shaped
# fake from scripts/contract_export.py, and asserts every field the frontend
# NEC code consumes is present in the response. This runs in the normal
# backend CI (pytest) so a backend serializer change that drops or renames a
# consumed field fails here even before the frontend contract workflow runs.
#
# The full end-to-end half lives in the frontend repo
# (app/timesheets/necContract.test.ts + scripts/contract/fixture.json, backend
# revision pinned in scripts/contract/counterpart.json there). The inline rows
# below mirror that shared fixture's shape; the asserted KEY SETS are the
# contract — keep them in step when a consumed field intentionally changes.
import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "contract_export", ROOT / "scripts" / "contract_export.py"
)
contract_export = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contract_export)
FakeDB = contract_export.FakeDB

from main import app  # noqa: E402
from app.auth import get_current_user  # noqa: E402

TABLES = {
    "employees": [
        {"id": 101, "employee_id": "E100", "first_name": "Tendai", "last_name": "Moyo",
         "position": "Fitter Class 1", "department": "Mechanical", "email": "",
         "is_active": True, "archived": False, "employment_type": "NEC",
         "created_at": "2026-01-05T08:00:00Z", "updated_at": "2026-01-05T08:00:00Z"},
    ],
    "timesheets": [
        {"id": 1, "employee_id": 101, "date": "2026-03-16", "start_time": "07:00",
         "end_time": "17:00", "regular_hours": 10, "overtime_hours": 0,
         "holiday_overtime_hours": 0, "nightshift_hours": 0, "standby_allowance": False,
         "nightshift_allowance": 0, "total_hours": 10, "status": "work", "notes": "",
         "overtime_periods": [], "callout_overtime_hours": 0, "callout_count": 0,
         "updated_at": "2026-03-16T08:00:00Z"},
        {"id": 3, "employee_id": 101, "date": "2026-04-03", "start_time": "07:00",
         "end_time": "17:00", "regular_hours": 10, "overtime_hours": 0,
         "holiday_overtime_hours": 0, "nightshift_hours": 0, "standby_allowance": False,
         "nightshift_allowance": 0, "total_hours": 10, "status": "holiday", "notes": "",
         "overtime_periods": [], "callout_overtime_hours": 0, "callout_count": 0,
         "updated_at": "2026-04-03T08:00:00Z"},
    ],
    "leaves": [
        {"id": 11, "employee_id": "E100", "employee_db_id": 101, "employee_name": "Tendai Moyo",
         "position": "Fitter Class 1", "contact_number": "", "leave_type": "annual",
         "start_date": "2026-03-20", "end_date": "2026-03-23", "total_days": 4,
         "status": "approved", "reason": "fixture", "emergency_contact": "",
         "handover_to": "", "applied_date": "2026-03-01", "notes": "",
         "created_at": "2026-03-01T08:00:00Z", "updated_at": "2026-03-01T08:00:00Z"},
    ],
    "overtime": [
        {"id": 21, "employee_id": "E100", "employee_db_id": 101, "date": "2026-03-24",
         "overtime_type": "regular", "start_time": "17:00", "end_time": "19:00",
         "hours": 2, "reason": "fixture", "status": "approved",
         "created_at": "2026-03-24T08:00:00Z", "updated_at": "2026-03-24T08:00:00Z"},
    ],
    "standby_schedules": [
        {"id": 31, "employee_id": "E100", "employee_name": "Tendai Moyo",
         "shift_type": "day", "on_days": 7, "off_days": 0,
         "cycle_start_date": "2026-03-13",
         "standby_periods": [{"from": "2026-03-30", "to": "2026-03-31"}],
         "is_active": True, "designation": "Fitter Class 1", "department": "Mechanical",
         "created_at": "2026-03-01T08:00:00Z", "updated_at": "2026-03-01T08:00:00Z"},
    ],
}

PERIOD = "start_date=2026-03-13&end_date=2026-04-12"
CALLS = {
    "employees": "/api/employees",
    "timesheets": f"/api/timesheets?{PERIOD}&view=nec-register",
    "leaves": f"/api/leaves?{PERIOD}",
    "overtime": f"/api/overtime?{PERIOD}",
    "standby": "/api/standby",
}

# Fields the frontend NEC code reads (useTimesheetsData mappers + merge/totals).
# Superset assertions: additive backend fields are fine, removals/renames fail.
REQUIRED_KEYS = {
    "employees": {"id", "employee_id", "first_name", "last_name", "position",
                  "email", "is_active", "employment_type"},
    "timesheets": {"id", "employee_id", "date", "start_time", "end_time",
                   "regular_hours", "overtime_hours", "holiday_overtime_hours",
                   "nightshift_hours", "standby_allowance", "nightshift_allowance",
                   "total_hours", "status", "overtime_periods",
                   "callout_overtime_hours", "callout_count", "updated_at"},
    "leaves": {"id", "employee_id", "employee_db_id", "leave_type", "start_date", "end_date",
               "total_days", "status", "overtime_id"},
    "overtime": {"id", "employee_id", "employee_db_id", "date", "overtime_type",
                 "start_time", "end_time", "hours", "status"},
    "standby": {"id", "employee_id", "shift_type", "cycle_start_date",
                "standby_periods", "is_active"},
}


@pytest.fixture()
def contract_client(monkeypatch):
    import sys
    fake = FakeDB(TABLES)
    patched = []
    for name in ("employees", "timesheets", "leaves", "overtime", "standby"):
        mod = sys.modules.get(f"app.routers.{name}")
        assert mod is not None and hasattr(mod, "supabase"), f"router module {name} not patchable"
        monkeypatch.setattr(mod, "supabase", fake)
        patched.append(name)
    assert len(patched) == 5
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user,
        lambda: {"id": "contract-admin", "role": "admin", "email": "contract@example.invalid"},
    )
    return TestClient(app, raise_server_exceptions=False)


def _data(body):
    return body["data"] if isinstance(body, dict) and "data" in body else body


@pytest.mark.parametrize("endpoint", list(CALLS.keys()))
def test_nec_endpoint_response_shape(contract_client, endpoint):
    r = contract_client.get(CALLS[endpoint])
    assert r.status_code == 200, f"{CALLS[endpoint]} -> {r.status_code}: {r.text[:300]}"
    rows = _data(r.json())
    assert rows, f"{endpoint}: expected at least one fixture row"
    for row in rows:
        missing = REQUIRED_KEYS[endpoint] - set(row.keys())
        assert not missing, f"{endpoint}: response missing FE-consumed fields {sorted(missing)}"


def test_nec_endpoint_value_types(contract_client):
    ts = _data(contract_client.get(CALLS["timesheets"]).json())
    assert isinstance(ts[0]["regular_hours"], (int, float))
    assert isinstance(ts[0]["overtime_periods"], list)
    assert isinstance(ts[0]["standby_allowance"], bool)
    sb = _data(contract_client.get(CALLS["standby"]).json())
    assert isinstance(sb[0]["standby_periods"], list)
    assert sb[0]["standby_periods"][0]["from"] == "2026-03-30"
