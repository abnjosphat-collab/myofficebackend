# tests/test_vehicle_status.py — the service countdown rules (app/vehicle_status.py):
# due when ANY dimension (km, hours, months) runs out; soon within 10% of a km/hours
# interval or 30 days on months; no reading and no plan are their own states, never
# silently "ok".
from datetime import date

from app.vehicle_status import compute_status, status_sort_key

TODAY = date(2026, 12, 15)
PLAN = {"service_km_interval": 10000, "service_hours_interval": 500, "service_months_interval": 6}
VEHICLE = {"id": 1, "created_at": "2026-01-01T00:00:00Z", "licence_expiry": "2027-06-01", "roadworthy_expiry": "2026-12-01"}


def _status(reading=None, service=None, plan=PLAN, vehicle=VEHICLE):
    return compute_status(vehicle, reading, service, plan, TODAY)


def test_ok_mid_interval():
    s = _status(reading={"odometer_km": 4000, "engine_hours": 200},
                service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert s["state"] == "ok"
    assert s["km_left"] == 7000
    assert s["hours_left"] == 400
    assert s["service_recorded"] is True


def test_due_by_km():
    s = _status(reading={"odometer_km": 11000, "engine_hours": 200},
                service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert s["state"] == "due"
    assert s["worst_dimension"] == "km"
    assert s["km_left"] == 0


def test_due_by_hours_even_when_km_fine():
    s = _status(reading={"odometer_km": 3000, "engine_hours": 650},
                service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert s["state"] == "due"
    assert s["worst_dimension"] == "hours"


def test_due_by_months():
    s = _status(reading={"odometer_km": 2000, "engine_hours": 100},
                service={"service_date": "2026-06-10", "odometer_km": 1000, "engine_hours": 50})
    assert s["state"] == "due"
    assert s["worst_dimension"] == "months"
    assert s["days_left"] < 0


def test_soon_within_ten_percent_km():
    s = _status(reading={"odometer_km": 10200, "engine_hours": 200},
                service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert s["state"] == "soon"


def test_soon_within_thirty_days_on_months():
    # Service 2026-06-20 + 6 months = due 2026-12-20, five days after TODAY.
    s = _status(reading={"odometer_km": 2000, "engine_hours": 100},
                service={"service_date": "2026-06-20", "odometer_km": 1000, "engine_hours": 50})
    assert s["state"] == "soon"
    assert s["days_left"] == 5


def test_no_reading_is_not_ok():
    s = _status(reading=None, service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert s["state"] == "no_reading"


def test_no_plan():
    s = _status(reading={"odometer_km": 100, "engine_hours": 10}, plan=None)
    assert s["state"] == "no_plan"
    assert s["km_left"] is None


def test_no_service_recorded_counts_from_zero_and_says_so():
    vehicle = {**VEHICLE, "created_at": "2026-11-01T00:00:00Z"}  # recent: months dimension stays ok
    s = _status(reading={"odometer_km": 9500, "engine_hours": 100}, service=None, vehicle=vehicle)
    assert s["service_recorded"] is False
    assert s["km_left"] == 500
    assert s["state"] == "soon"
    assert s["worst_dimension"] == "km"


def test_months_clamp_jan31_to_feb28():
    vehicle = {"id": 2, "created_at": "2026-01-31T00:00:00Z"}
    plan = {"service_km_interval": None, "service_hours_interval": None, "service_months_interval": 1}
    s = compute_status(vehicle, {"odometer_km": 1}, None, plan, date(2026, 3, 1))
    # Baseline date 31 Jan + 1 month clamps to 28 Feb 2026; 1 Mar is past it.
    assert s["days_left"] == -1
    assert s["state"] == "due"


def test_licence_and_roadworthy_days():
    s = _status(reading={"odometer_km": 100, "engine_hours": 5})
    assert s["licence_days"] == (date(2027, 6, 1) - TODAY).days
    assert s["roadworthy_days"] == -14  # overdue, reported but does not drive service state


def test_sort_worst_first():
    due = _status(reading={"odometer_km": 11000, "engine_hours": 200},
                  service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    ok = _status(reading={"odometer_km": 2000, "engine_hours": 100},
                 service={"service_date": "2026-10-01", "odometer_km": 1000, "engine_hours": 100})
    assert status_sort_key(due) < status_sort_key(ok)
