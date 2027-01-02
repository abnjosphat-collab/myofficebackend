"""Vehicle service countdown — pure logic, no database (unit-tested directly).

A vehicle is due for service when ANY of its plan dimensions runs out: km since the
last recorded service, engine hours since the last service, or calendar months since
the last service date. The overall state is the worst dimension. With no service
recorded yet, the baseline is 0 km / 0 hours and the vehicle's created date for the
months dimension, and the result says so (`service_recorded: False`) instead of
pretending a service happened.

States: "due" (a dimension is at or past its limit), "soon" (within 10% of a km/hours
interval, or within 30 days on the months dimension), "ok", "no_reading" (plan exists
but no odometer/hours reading recorded yet), "no_plan" (no service plan for the type).
Licence/roadworthy days are reported alongside; they never drive the service state.

A missing meter never hides a confirmed calendar limit: when both meters are missing
but the months dimension is already due, the state stays "due" by months; otherwise
"no_reading" stands (with the calendar remainder still reported) until a reading lands.
"""
from datetime import date, datetime
from typing import Optional

DUE_SOON_PCT = 0.10
DUE_SOON_DAYS = 30

_STATE_ORDER = {"due": 0, "soon": 1, "no_reading": 2, "no_plan": 3, "ok": 4}


def _num(value) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _day(value) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _add_months(day: date, months: int) -> date:
    total = day.month - 1 + months
    year = day.year + total // 12
    month = total % 12 + 1
    # Clamp the day to the target month's length (31 Jan + 1 month -> 28/29 Feb).
    if month == 12:
        next_first = date(year + 1, 1, 1)
    else:
        next_first = date(year, month + 1, 1)
    last_day = (next_first - date(year, month, 1)).days
    return date(year, month, min(day.day, last_day))


def _dimension(left, interval, soon_left):
    """(state, pct_left) for one dimension; left/interval may be None."""
    if left is None or not interval:
        return None, None
    pct = left / interval
    if left <= 0:
        return "due", pct
    if soon_left is not None and left <= soon_left:
        return "soon", pct
    return "ok", pct


def compute_status(vehicle: dict, latest_reading: Optional[dict], latest_service: Optional[dict],
                   plan: Optional[dict], today: date) -> dict:
    current_km = _num((latest_reading or {}).get("odometer_km"))
    current_hours = _num((latest_reading or {}).get("engine_hours"))

    licence_days = None
    licence = _day(vehicle.get("licence_expiry"))
    if licence:
        licence_days = (licence - today).days
    roadworthy_days = None
    roadworthy = _day(vehicle.get("roadworthy_expiry"))
    if roadworthy:
        roadworthy_days = (roadworthy - today).days

    result = {
        "vehicle_id": vehicle.get("id"),
        "current_km": current_km,
        "current_hours": current_hours,
        "service_recorded": latest_service is not None,
        "km_left": None,
        "hours_left": None,
        "days_left": None,
        "km_pct_left": None,
        "hours_pct_left": None,
        "worst_dimension": None,
        "licence_days": licence_days,
        "roadworthy_days": roadworthy_days,
        "state": "no_plan",
    }
    if not plan:
        return result

    base_km = _num((latest_service or {}).get("odometer_km")) or 0.0
    base_hours = _num((latest_service or {}).get("engine_hours")) or 0.0
    base_date = _day((latest_service or {}).get("service_date")) or _day(vehicle.get("created_at")) or today

    km_interval = _num(plan.get("service_km_interval"))
    hours_interval = _num(plan.get("service_hours_interval"))
    months_interval = plan.get("service_months_interval")
    months_interval = int(months_interval) if months_interval else None

    km_left = (km_interval - (current_km - base_km)) if (km_interval and current_km is not None) else None
    hours_left = (hours_interval - (current_hours - base_hours)) if (hours_interval and current_hours is not None) else None
    days_left = None
    if months_interval:
        days_left = (_add_months(base_date, months_interval) - today).days

    km_soon = km_interval * DUE_SOON_PCT if km_interval is not None else None
    hours_soon = hours_interval * DUE_SOON_PCT if hours_interval is not None else None
    km_state, km_pct = _dimension(km_left, km_interval, km_soon)
    hours_state, hours_pct = _dimension(hours_left, hours_interval, hours_soon)
    # Months dimension works in days: due at <= 0, soon within DUE_SOON_DAYS.
    months_state = None
    months_pct = None
    if days_left is not None:
        if days_left <= 0:
            months_state = "due"
        elif days_left <= DUE_SOON_DAYS:
            months_state = "soon"
        else:
            months_state = "ok"
        months_pct = days_left / (months_interval * 30.0)

    result.update({
        "km_left": km_left,
        "hours_left": hours_left,
        "days_left": days_left,
        "km_pct_left": km_pct,
        "hours_pct_left": hours_pct,
    })

    if current_km is None and current_hours is None and (km_interval or hours_interval):
        # Missing meters must not hide a calendar limit that is already due.
        if months_state != "due":
            result["state"] = "no_reading"
            if months_state == "soon":
                result["worst_dimension"] = "months"  # the calendar reason stays visible
            return result

    ranked = [("km", km_state, km_pct), ("hours", hours_state, hours_pct), ("months", months_state, months_pct)]
    live = [(name, st, pct) for name, st, pct in ranked if st]
    if not live:
        result["state"] = "no_plan"
        return result
    worst_name, worst_state, _ = min(live, key=lambda t: _STATE_ORDER[t[1]])
    result["state"] = worst_state
    result["worst_dimension"] = worst_name
    return result


def status_sort_key(status: dict):
    """Worst-first ordering for the dashboard: due, soon, no_reading, no_plan, ok;
    within a state, the smallest remaining fraction first."""
    pcts = [p for p in (status.get("km_pct_left"), status.get("hours_pct_left")) if isinstance(p, (int, float))]
    return (_STATE_ORDER.get(str(status.get("state") or ""), 9), min(pcts) if pcts else 9.9)
