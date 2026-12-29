# tests/test_ppe_stats.py — get_ppe_stats()' expiry-window logic (expired vs expiring
# within 30 days, only counting active-status records) had zero tests despite being
# safety-critical: PPE past its replacement date is a real compliance risk, and this
# is the number that drives the dashboard's expiry warnings.

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app.clock as clock_mod
import app.routers.ppe as ppe_mod
from app.clock import today_harare
from app.routers.ppe import get_ppe_stats


# 23:30 UTC is already the next day in Harare (UTC+2): the audit's F-12
# scenario. The frozen date is deliberately far from any run date so a UTC
# "today" fails these tests deterministically (until 2030).
FROZEN_HARARE = datetime(2030, 5, 6, 1, 30, tzinfo=ZoneInfo("Africa/Harare"))


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(clock_mod, "now_harare", lambda: FROZEN_HARARE)


class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeTable:
    def __init__(self, response_data):
        self._response = response_data
        self._range = None

    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def order(self, *a, **k): return self
    def range(self, start, end):
        self._range = (start, end)
        return self
    def execute(self):
        if not self._range:
            return _Resp(self._response)
        start, end = self._range
        return _Resp(self._response[start:end + 1])


class _FakeSupabase:
    def __init__(self, records, employees=None):
        self._records = records
        self._employees = employees or []

    def table(self, name=None):
        return _FakeTable(self._employees if name == "employees" else self._records)


@pytest.fixture
def patch_supabase(monkeypatch):
    def _patch(records, employees=None):
        monkeypatch.setattr(ppe_mod, "supabase", _FakeSupabase(records, employees))
    return _patch


def _iso(days_from_today: int) -> str:
    return (today_harare() + timedelta(days=days_from_today)).strftime("%Y-%m-%d")


async def test_empty_records_is_all_zero(patch_supabase):
    patch_supabase([])
    stats = await get_ppe_stats()
    assert stats["total_records"] == 0
    assert stats["expired"] == 0
    assert stats["expiring_soon"] == 0
    assert stats["invalid_expiry"] == 0


async def test_expired_record_is_counted(patch_supabase):
    records = [{"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": _iso(-1)}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expired"] == 1
    assert stats["expiring_soon"] == 0


async def test_expiry_today_counts_as_expired(patch_supabase):
    # Owner decision 29 Dec 2026: the Due items list rule wins — today counts as overdue,
    # so the Home tile and the list classify expiry day the same way.
    records = [{"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": _iso(0)}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expired"] == 1
    assert stats["expiring_soon"] == 0


async def test_archived_employee_records_are_excluded_from_expiry_buckets(patch_supabase):
    # Archived people are never listed as due, so the counts exclude them too — matched
    # by register id and by employee number code.
    records = [
        {"id": 1, "employee_id": "E1", "employee_db_id": 7, "status": "active", "condition": "good", "expiry_date": _iso(-5)},
        {"id": 2, "employee_id": "E9", "employee_db_id": None, "status": "active", "condition": "good", "expiry_date": _iso(10)},
        {"id": 3, "employee_id": "E3", "employee_db_id": 8, "status": "active", "condition": "good", "expiry_date": _iso(10)},
    ]
    employees = [{"id": 7, "employee_id": "E1"}, {"id": 99, "employee_id": "E9"}]
    patch_supabase(records, employees)
    stats = await get_ppe_stats()
    assert stats["expired"] == 0
    assert stats["expiring_soon"] == 1


async def test_expiring_within_30_days_is_counted(patch_supabase):
    records = [{"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": _iso(15)}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expiring_soon"] == 1
    assert stats["expired"] == 0


@pytest.mark.parametrize("days_out,expected_bucket", [(30, "expiring_soon"), (31, "neither")])
async def test_30_day_boundary(patch_supabase, days_out, expected_bucket):
    records = [{"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": _iso(days_out)}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    if expected_bucket == "expiring_soon":
        assert stats["expiring_soon"] == 1
        assert stats["expired"] == 0
    else:
        assert stats["expiring_soon"] == 0
        assert stats["expired"] == 0


async def test_expired_item_with_non_active_status_is_not_counted(patch_supabase):
    # A retired/replaced item's old expiry date shouldn't still trigger an expiry
    # warning - only 'active' records are checked.
    records = [{"id": 1, "employee_id": "E1", "status": "replaced", "condition": "worn", "expiry_date": _iso(-100)}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expired"] == 0
    assert stats["expiring_soon"] == 0


async def test_malformed_expiry_date_is_counted_not_a_crash(patch_supabase):
    records = [{"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": "not-a-date"}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expired"] == 0
    assert stats["expiring_soon"] == 0
    assert stats["invalid_expiry"] == 1  # surfaced so the record can be repaired, not silently dropped
    assert stats["total_records"] == 1  # still counted as a record, just not in the expiry buckets


async def test_malformed_expiry_on_non_active_record_is_not_counted(patch_supabase):
    records = [{"id": 1, "employee_id": "E1", "status": "replaced", "condition": "worn", "expiry_date": "not-a-date"}]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["invalid_expiry"] == 0


async def test_status_and_condition_breakdowns_and_unique_employees(patch_supabase):
    records = [
        {"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": None},
        {"id": 2, "employee_id": "E1", "status": "active", "condition": "worn", "expiry_date": None},
        {"id": 3, "employee_id": "E2", "status": "replaced", "condition": "good", "expiry_date": None},
    ]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["total_records"] == 3
    assert stats["unique_employees"] == 2
    assert stats["status_breakdown"] == {"active": 2, "replaced": 1}
    assert stats["condition_breakdown"] == {"good": 2, "worn": 1}


async def test_stats_pages_past_supabase_default_limit(patch_supabase):
    records = [
        {"id": index, "employee_id": f"E{index}", "status": "active", "condition": "good", "expiry_date": None}
        for index in range(1, 1002)
    ]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["total_records"] == 1001
    assert stats["unique_employees"] == 1001
    assert stats["status_breakdown"] == {"active": 1001}


async def test_expiry_buckets_use_the_harare_date_near_midnight_utc(patch_supabase, frozen_clock):
    # At 23:30 UTC Harare is already on 2030-05-06. Prior and same-day
    # expiries are overdue, and the next Harare day's expiry is near due.
    records = [
        {"id": 1, "employee_id": "E1", "status": "active", "condition": "good", "expiry_date": "2030-05-06"},
        {"id": 2, "employee_id": "E2", "status": "active", "condition": "good", "expiry_date": "2030-05-05"},
        {"id": 3, "employee_id": "E3", "status": "active", "condition": "good", "expiry_date": "2030-05-07"},
    ]
    patch_supabase(records)
    stats = await get_ppe_stats()
    assert stats["expiring_soon"] == 1
    assert stats["expired"] == 2
