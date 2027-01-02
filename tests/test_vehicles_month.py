# tests/test_vehicles_month.py — the Vehicles Month workflow backend: the calendar
# limit staying visible without meter readings, per-meter latest values on the
# dashboard, the bounded month read, and the fleet-day batch save (partial meters,
# canonical checkpoint, same-day conflicts, expected-value concurrency).

from datetime import date

import pytest
from fastapi import HTTPException

import app.routers.vehicles as vehicles_router
from app.routers.vehicles import (
    get_vehicle_readings_for_month, save_vehicle_day_readings,
    DayBatchRequest, DayVehicleReading, vehicle_dashboard,
)
from app.vehicle_status import compute_status
from tests._compressors_fake import FakeSupabase

TODAY = date(2026, 12, 15)
PLAN = {"service_km_interval": 10000, "service_hours_interval": 500, "service_months_interval": 6}
VEHICLE = {"id": 1, "created_at": "2026-01-01T00:00:00Z"}


def _vehicle(**overrides):
    base = {"id": 1, "fleet_number": "P09", "plate": None, "make_model": None,
            "vehicle_type": "Open truck", "status": "active",
            "licence_expiry": None, "roadworthy_expiry": None,
            "created_at": "2026-01-01T00:00:00Z"}
    base.update(overrides)
    return base


def _reading(**overrides):
    base = {"id": 1, "vehicle_id": 1, "reading_date": "2025-12-20",
            "odometer_km": 8800.0, "engine_hours": 470.0, "recorded_by": "clerk1"}
    base.update(overrides)
    return base


def _patch(monkeypatch, fake):
    monkeypatch.setattr(vehicles_router, "supabase", fake)


# ─── compute_status: calendar limit visible without meters ────────────────────────

def test_due_by_months_stays_visible_with_no_meter_readings():
    s = compute_status(VEHICLE, None,
                       {"service_date": "2026-06-10", "odometer_km": 1000, "engine_hours": 100},
                       PLAN, TODAY)
    assert s["state"] == "due"
    assert s["worst_dimension"] == "months"
    assert s["days_left"] < 0


def test_no_reading_stands_when_months_not_due_but_reason_is_reported():
    s = compute_status(VEHICLE, None,
                       {"service_date": "2026-06-20", "odometer_km": 1000, "engine_hours": 100},
                       PLAN, TODAY)
    assert s["state"] == "no_reading"
    assert s["days_left"] == 5
    assert s["worst_dimension"] == "months"


def test_no_reading_still_when_no_months_interval():
    plan = {"service_km_interval": 10000, "service_hours_interval": 500, "service_months_interval": None}
    s = compute_status(VEHICLE, None, None, plan, TODAY)
    assert s["state"] == "no_reading"


# ─── dashboard: latest value per meter, not latest row ────────────────────────────

async def test_dashboard_uses_latest_value_per_meter(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [
            _reading(id=5, reading_date="2026-12-20", odometer_km=9500.0, engine_hours=None),
            _reading(id=4, reading_date="2026-12-01", odometer_km=9000.0, engine_hours=480.0),
        ],
        "vehicle_services": [
            {"id": 1, "vehicle_id": 1, "service_date": "2026-10-01",
             "odometer_km": 1000.0, "engine_hours": 100.0},
        ],
        "vehicle_service_plans": [{"vehicle_type": "Open truck", **PLAN}],
    })
    _patch(monkeypatch, fake)
    rows = await vehicle_dashboard()
    [row] = rows
    assert row["service"]["current_km"] == 9500.0
    assert row["service"]["current_hours"] == 480.0  # from the older row, not hidden
    assert row["service"]["km_left"] == 1500.0
    assert row["service"]["hours_left"] == 120.0


# ─── month read ───────────────────────────────────────────────────────────────────

async def test_month_payload_predecessors_per_meter_and_service(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [
            _reading(id=1, reading_date="2025-12-20", odometer_km=8800.0, engine_hours=470.0),
            _reading(id=2, reading_date="2025-12-31", odometer_km=9000.0, engine_hours=None),
            _reading(id=3, reading_date="2026-01-05", odometer_km=9500.0, engine_hours=None),
        ],
        "vehicle_services": [
            {"id": 1, "vehicle_id": 1, "service_date": "2025-10-01",
             "odometer_km": 1000.0, "engine_hours": 100.0},
        ],
        "vehicle_service_plans": [{"vehicle_type": "Open truck", **PLAN}],
    })
    _patch(monkeypatch, fake)
    payload = await get_vehicle_readings_for_month(month="2026-01")
    assert payload["days_in_month"] == 31
    [unit] = payload["units"]
    assert unit["predecessor_km"] == {"date": "2025-12-31", "value": 9000.0}
    # The km-only 31 Dec row must not hide the hours last known on 20 Dec.
    assert unit["predecessor_hours"] == {"date": "2025-12-20", "value": 470.0}
    assert [r["reading_date"] for r in unit["readings"]] == ["2026-01-05"]
    assert unit["service"]["current_km"] == 9500.0
    assert unit["service"]["current_hours"] == 470.0
    assert unit["plan"]["service_km_interval"] == 10000


async def test_month_invalid_format_is_400(monkeypatch):
    _patch(monkeypatch, FakeSupabase({"vehicles": []}))
    with pytest.raises(HTTPException) as exc:
        await get_vehicle_readings_for_month(month="2026-13-01")
    assert exc.value.status_code == 400


# ─── day batch save ───────────────────────────────────────────────────────────────

def _batch(date_str, *rows):
    return DayBatchRequest(date=date_str, readings=list(rows))


async def test_batch_km_only_insert_stamps_recorder(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [_reading()],
    })
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, odometer_km=9500.0)),
        current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "saved"
    stored = [r for r in fake.state.tables["vehicle_readings"] if r["reading_date"] == "2026-01-05"][0]
    assert stored["odometer_km"] == 9500.0
    assert stored.get("engine_hours") is None  # not entered, not zeroed
    assert stored["recorded_by"]  # stamped server-side from the session


async def test_batch_hours_only_update_preserves_kilometres(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [_reading(id=9, reading_date="2026-01-05",
                                      odometer_km=9500.0, engine_hours=300.0)],
    })
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, engine_hours=310.0)),
        current_user={})
    assert result["outcomes"][0]["status"] == "saved"
    stored = fake.state.tables["vehicle_readings"][0]
    assert stored["odometer_km"] == 9500.0  # untouched
    assert stored["engine_hours"] == 310.0
    assert stored["recorded_by"] == "clerk1"  # never rewritten by a batch save
    assert len(fake.state.tables["vehicle_readings"]) == 1


async def test_batch_future_date_is_400(monkeypatch):
    _patch(monkeypatch, FakeSupabase({"vehicles": [_vehicle()]}))
    with pytest.raises(HTTPException) as exc:
        await save_vehicle_day_readings(
            request=_batch("2999-01-01", DayVehicleReading(vehicle_id=1, odometer_km=10.0)),
            current_user={})
    assert exc.value.status_code == 400


async def test_batch_regression_needs_correction_and_writes_nothing(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [_reading()],  # 2025-12-20: 8800 km / 470 h
    })
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05",
                       DayVehicleReading(vehicle_id=1, odometer_km=8700.0, engine_hours=475.0)),
        current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "needs_correction"
    assert "below the previous reading" in outcome["message"]
    assert len(fake.state.tables["vehicle_readings"]) == 1  # valid hours not half-written either


async def test_batch_negative_and_non_finite_need_correction(monkeypatch):
    fake = FakeSupabase({"vehicles": [_vehicle()], "vehicle_readings": [_reading()]})
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05",
                       DayVehicleReading(vehicle_id=1, odometer_km=-1.0),
                       DayVehicleReading(vehicle_id=1, engine_hours=float("inf"))),
        current_user={})
    assert [o["status"] for o in result["outcomes"]] == ["needs_correction", "needs_correction"]


async def test_batch_above_next_saved_reading_needs_correction(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [
            _reading(id=1, reading_date="2025-12-20"),
            _reading(id=2, reading_date="2026-01-10", odometer_km=9600.0, engine_hours=500.0),
        ],
    })
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, odometer_km=9700.0)),
        current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "needs_correction"
    assert "above the next saved reading" in outcome["message"]
    assert len(fake.state.tables["vehicle_readings"]) == 2


async def test_batch_same_day_disagreement_blocks_that_meter_only(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [
            _reading(id=1, reading_date="2025-12-20"),
            _reading(id=2, reading_date="2026-01-05", odometer_km=9500.0, engine_hours=480.0),
            _reading(id=3, reading_date="2026-01-05", odometer_km=9510.0, engine_hours=480.0),
        ],
    })
    _patch(monkeypatch, fake)
    blocked = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, odometer_km=9520.0)),
        current_user={})
    assert blocked["outcomes"][0]["status"] == "needs_correction"
    assert "Review the vehicle's reading history" in blocked["outcomes"][0]["message"]
    assert fake.state.tables["vehicle_readings"][2]["odometer_km"] == 9510.0  # untouched
    # Hours agree across the day's rows, so an hours-only correction still saves onto
    # the checkpoint (highest-id) row; the other row's history is preserved.
    ok = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, engine_hours=485.0)),
        current_user={})
    assert ok["outcomes"][0]["status"] == "saved"
    rows = fake.state.tables["vehicle_readings"]
    assert [r for r in rows if r["id"] == 3][0]["engine_hours"] == 485.0
    assert [r for r in rows if r["id"] == 2][0]["engine_hours"] == 480.0
    assert len(rows) == 3


async def test_batch_stale_expected_values_are_a_conflict(monkeypatch):
    fake = FakeSupabase({
        "vehicles": [_vehicle()],
        "vehicle_readings": [_reading(id=9, reading_date="2026-01-05",
                                      odometer_km=9500.0, engine_hours=480.0)],
    })
    _patch(monkeypatch, fake)
    stale = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(
            vehicle_id=1, engine_hours=485.0, expected_km=9400.0, expected_hours=480.0)),
        current_user={})
    assert stale["outcomes"][0]["status"] == "conflict"
    assert fake.state.tables["vehicle_readings"][0]["engine_hours"] == 480.0  # not overwritten
    fresh = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(
            vehicle_id=1, engine_hours=485.0, expected_km=9500.0, expected_hours=480.0)),
        current_user={})
    assert fresh["outcomes"][0]["status"] == "saved"
    assert fake.state.tables["vehicle_readings"][0]["engine_hours"] == 485.0


async def test_batch_db_failure_is_an_error_outcome(monkeypatch):
    fake = FakeSupabase({"vehicles": [_vehicle()], "vehicle_readings": [_reading()]})
    fake.fail_once("vehicle_readings", "insert", "connection reset by peer")
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05", DayVehicleReading(vehicle_id=1, odometer_km=9500.0)),
        current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "error"
    assert "not confirmed" in outcome["message"]
    assert len(fake.state.tables["vehicle_readings"]) == 1


async def test_batch_unknown_vehicle_and_empty_row_need_correction(monkeypatch):
    fake = FakeSupabase({"vehicles": [_vehicle()], "vehicle_readings": [_reading()]})
    _patch(monkeypatch, fake)
    result = await save_vehicle_day_readings(
        request=_batch("2026-01-05",
                       DayVehicleReading(vehicle_id=99, odometer_km=10.0),
                       DayVehicleReading(vehicle_id=1)),
        current_user={})
    assert [o["status"] for o in result["outcomes"]] == ["needs_correction", "needs_correction"]
    assert len(fake.state.tables["vehicle_readings"]) == 1
