# Zimbabwe public holidays — mirrors frontend/lib/zimHolidays.ts.
# Scope (F-7): the operational list behind leave working-day exclusion
# (app/leave_days.py) and the PPE/tools working calendars. Both copies are pinned
# to the same dates by tests/fixtures/zim_holidays_parity.json here and
# lib/zimHolidays.fixture.json in the frontend repo (kept byte-identical).
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

MUNHUMUTAPA_DAY_FIRST_YEAR = 2026


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


@lru_cache(maxsize=32)
def zim_holidays_for_year(year: int) -> dict[str, str]:
    easter = _easter_sunday(year)
    heroes = _nth_weekday_of_month(year, 8, 0, 2)  # 2nd Monday of August
    holidays = {
        f"{year}-01-01": "New Year's Day",
        f"{year}-02-21": "Robert Gabriel Mugabe National Youth Day",
        (easter - timedelta(days=2)).isoformat(): "Good Friday",
        (easter - timedelta(days=1)).isoformat(): "Easter Saturday",
        easter.isoformat(): "Easter Sunday",
        (easter + timedelta(days=1)).isoformat(): "Easter Monday",
        f"{year}-04-18": "Independence Day",
        f"{year}-05-01": "Workers' Day",
        f"{year}-05-25": "Africa Day",
        **(
            {f"{year}-09-15": "Munhumutapa Day"}
            if year >= MUNHUMUTAPA_DAY_FIRST_YEAR
            else {}
        ),
        heroes.isoformat(): "Heroes' Day",
        (heroes + timedelta(days=1)).isoformat(): "Defence Forces Day",
        f"{year}-12-22": "Unity Day",
        f"{year}-12-25": "Christmas Day",
        f"{year}-12-26": "Boxing Day",
    }
    # Act s2 provisos: a scheduled holiday falling on Sunday is also observed the
    # following Monday (skipped when that Monday is itself scheduled, e.g. Easter
    # Monday); Boxing Day falling on Monday extends to Tuesday. Owner-approved.
    scheduled = set(holidays)
    for date_str, name in list(holidays.items()):
        d = date.fromisoformat(date_str)
        if d.weekday() == 6:  # Sunday
            monday = (d + timedelta(days=1)).isoformat()
            if monday not in scheduled:
                holidays[monday] = f"{name} (observed)"
    boxing = date(year, 12, 26)
    if boxing.weekday() == 0:  # Monday
        tuesday = (boxing + timedelta(days=1)).isoformat()
        if tuesday not in scheduled:
            holidays[tuesday] = "Boxing Day (observed)"
    return holidays


def zim_holiday_name(date_str: str) -> str | None:
    try:
        year = int(date_str[:4])
    except ValueError:
        return None
    return zim_holidays_for_year(year).get(date_str)
