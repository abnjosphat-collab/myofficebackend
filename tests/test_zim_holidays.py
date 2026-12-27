import json
from datetime import date
from pathlib import Path

from app.leave_days import is_leave_working_day, is_working_day
from app.zim_holidays import MUNHUMUTAPA_DAY_FIRST_YEAR, zim_holiday_name, zim_holidays_for_year


def test_munhumutapa_day_from_2026_only():
    assert MUNHUMUTAPA_DAY_FIRST_YEAR == 2026
    assert zim_holiday_name("2025-09-15") is None
    assert zim_holiday_name("2026-09-15") == "Munhumutapa Day"
    h2025 = zim_holidays_for_year(2025)
    h2026 = zim_holidays_for_year(2026)
    assert "2025-09-15" not in h2025
    assert h2026["2026-09-15"] == "Munhumutapa Day"
    assert zim_holidays_for_year(2027)["2027-09-15"] == "Munhumutapa Day"


def test_matches_shared_fe_be_parity_fixture_2026_2028():
    # F-7: this fixture is byte-identical to motion-frontend/lib/zimHolidays.fixture.json.
    # The contract workflow diffs the two copies when both repos are checked out.
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "zim_holidays_parity.json").read_text(encoding="utf-8")
    )
    for year, expected in fixture.items():
        assert zim_holidays_for_year(int(year)) == expected, f"parity fixture year {year}"


def test_leave_working_day_intent_excludes_weekday_holidays():
    # F-7: leave working days are Mon-Fri excluding public holidays — the opposite
    # of the frontend timesheet-completion weekday rule (Mon-Fri including holidays).
    assert is_leave_working_day(date(2026, 9, 14)) is True   # Monday
    assert is_leave_working_day(date(2026, 9, 15)) is False  # Munhumutapa Day (Tue)
    assert is_leave_working_day(date(2026, 9, 12)) is False  # Saturday
    assert is_working_day is is_leave_working_day  # compat alias
