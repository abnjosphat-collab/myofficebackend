# tests/test_compressors_calc_helpers.py — the pure calc functions behind compressor
# maintenance tracking (calculate_efficiency, get_service_urgency,
# generate_service_intervals, calculate_daily_hours, validate_date_format,
# daily_hours_problem). compressors.py was 24% covered with no test file at all;
# these six are DB-free and drive real maintenance decisions (when a compressor's next
# service is due, how urgently) — aimed at the actual failure modes (div-by-zero,
# reversed meter readings, out-of-range loaded-vs-running hours) rather than
# happy-path-only coverage.

from app.routers.compressors import (
    calculate_efficiency, get_service_urgency, generate_service_intervals,
    calculate_daily_hours, validate_date_format, daily_hours_problem, ServiceUrgency,
)


# ─── calculate_efficiency ───────────────────────────────────────────────────────────

def test_efficiency_normal_case():
    assert calculate_efficiency(10, 8) == 80.0


def test_efficiency_zero_running_hours_is_zero_not_a_divide_by_zero_crash():
    assert calculate_efficiency(0, 0) == 0.0


def test_efficiency_rounds_to_one_decimal():
    assert calculate_efficiency(3, 1) == 33.3


def test_efficiency_is_capped_at_100_percent():
    # loaded > running shouldn't normally happen, but a bad reading must not report
    # an efficiency above 100%.
    assert calculate_efficiency(10, 15) == 100.0


# ─── get_service_urgency ────────────────────────────────────────────────────────────

def test_urgency_overdue_is_critical():
    assert get_service_urgency(-10) == ServiceUrgency.CRITICAL


def test_urgency_due_now_is_critical():
    assert get_service_urgency(0) == ServiceUrgency.CRITICAL


def test_urgency_within_7_days_is_high():
    assert get_service_urgency(8, avg_daily_hours=8.0) == ServiceUrgency.HIGH  # 1 day


def test_urgency_exactly_7_days_is_high_not_medium():
    assert get_service_urgency(56, avg_daily_hours=8.0) == ServiceUrgency.HIGH  # 7 days


def test_urgency_8_days_is_medium_not_high():
    assert get_service_urgency(64, avg_daily_hours=8.0) == ServiceUrgency.MEDIUM  # 8 days


def test_urgency_exactly_30_days_is_medium_not_low():
    assert get_service_urgency(240, avg_daily_hours=8.0) == ServiceUrgency.MEDIUM  # 30 days


def test_urgency_31_days_is_low():
    assert get_service_urgency(248, avg_daily_hours=8.0) == ServiceUrgency.LOW  # 31 days


def test_urgency_respects_custom_daily_hours():
    assert get_service_urgency(100, avg_daily_hours=10.0) == ServiceUrgency.MEDIUM  # 10 days


# ─── generate_service_intervals ─────────────────────────────────────────────────────

def test_intervals_from_zero_hours_returns_all():
    # Owner, 13 Oct 2026: 400/800/1000/2000/4000/8000 h — replaces the 1000–16000 ladder.
    assert generate_service_intervals(0) == [400, 800, 1000, 2000, 4000, 8000]


def test_intervals_excludes_already_passed():
    assert generate_service_intervals(1500) == [2000, 4000, 8000]
    assert generate_service_intervals(500) == [800, 1000, 2000, 4000, 8000]


def test_intervals_at_last_milestone_is_empty():
    assert generate_service_intervals(8000) == []


def test_intervals_past_last_milestone_is_empty():
    assert generate_service_intervals(20000) == []


# ─── calculate_daily_hours ──────────────────────────────────────────────────────────

def test_daily_hours_normal_case():
    assert calculate_daily_hours(100, 108) == 8.0


def test_daily_hours_no_change():
    assert calculate_daily_hours(100, 100) == 0.0


def test_daily_hours_reversed_meter_reading_clamps_to_zero():
    # A meter that reads lower than the previous reading (reset, entry error) must not
    # produce a negative daily-hours figure.
    assert calculate_daily_hours(100, 95) == 0.0


def test_daily_hours_rounds_to_two_decimals():
    assert calculate_daily_hours(100.111, 108.3339) == 8.22


# ─── validate_date_format ───────────────────────────────────────────────────────────

def test_valid_date_accepted():
    assert validate_date_format("2024-01-15") is True


def test_invalid_month_rejected():
    assert validate_date_format("2024-13-01") is False


def test_nonexistent_day_rejected():
    assert validate_date_format("2024-02-30") is False


def test_non_date_string_rejected():
    assert validate_date_format("not-a-date") is False


def test_empty_string_rejected():
    assert validate_date_format("") is False


# ─── daily_hours_problem ────────────────────────────────────────────────────────────

def test_daily_problem_none_for_a_valid_reading():
    assert daily_hours_problem(100, 80, 108, 86) is None


def test_daily_problem_rejects_loaded_increase_above_running_increase():
    # The old clamp silently rewrote the loaded total here; the reading must be
    # rejected instead so the operator corrects the meters they actually saw.
    problem = daily_hours_problem(100, 80, 105, 95)
    assert problem is not None and "exceed the hours run" in problem


def test_daily_problem_rejects_negative_and_non_finite():
    assert "negative" in daily_hours_problem(0, 0, -1, 0)
    assert "numbers" in daily_hours_problem(0, 0, float("inf"), 0)
    assert "numbers" in daily_hours_problem(0, 0, 10, float("nan"))


def test_daily_problem_rejects_loaded_above_running_and_regressions():
    assert "exceed the running meter" in daily_hours_problem(0, 0, 10, 12)
    assert "less than the previous total" in daily_hours_problem(100, 80, 90, 86)
    assert "less than the previous total" in daily_hours_problem(100, 80, 108, 70)
