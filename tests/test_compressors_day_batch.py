# tests/test_compressors_day_batch.py — the Month grid's fleet reads and writes:
# get_readings_for_month (one bounded read: predecessor + in-month readings +
# completions per unit) and save_day_readings (one date for the whole fleet with
# per-row saved / needs_correction / conflict outcomes, no clamping, optional
# measurements preserved, backdated edits recomputing only the next reading's
# daily hours).

import pytest
from fastapi import HTTPException

from app.routers.compressors import (
    get_readings_for_month, save_day_readings, DayBatchRequest, DayReadingWrite,
    COMPRESSORS_TABLE, READINGS_TABLE, SERVICE_RECORDS_TABLE, SERVICE_INTERVALS_TABLE,
)
from tests._compressors_fake import FakeSupabase


def _compressor(**overrides):
    base = {
        "id": "c1", "name": "Compressor A", "status": "running",
        "initial_total_running": 100.0, "initial_total_loaded": 80.0,
        "total_running_hours": 100.0, "total_loaded_hours": 80.0,
        "created_at": "2024-01-01T00:00:00",
    }
    base.update(overrides)
    return base


def _reading(**overrides):
    base = {
        "id": "r1", "compressor_id": "c1", "date": "2024-01-14",
        "total_running_hours": 100.0, "total_loaded_hours": 80.0,
        "daily_running_hours": 8.0, "daily_loaded_hours": 6.0, "efficiency": 75.0,
        "pressure": 7.5, "temperature": 60.0, "notes": "morning check",
        "created_at": "2024-01-14T09:00:00", "updated_at": "2024-01-14T09:00:00",
    }
    base.update(overrides)
    return base


def _batch(date, *rows):
    return DayBatchRequest(date=date, readings=list(rows))


def _write(cid, running, loaded, expected=None):
    return DayReadingWrite(compressor_id=cid, running=running, loaded=loaded,
                           expected_updated_at=expected)


# ─── save_day_readings: whole-request rejection ─────────────────────────────────────

async def test_batch_future_date_is_400():
    fake = FakeSupabase({COMPRESSORS_TABLE: [_compressor()]})
    with pytest.raises(HTTPException) as exc:
        await save_day_readings(request=_batch("2999-01-01", _write("c1", 10, 5)),
                                supabase_client=fake, current_user={})
    assert exc.value.status_code == 400
    assert "future" in exc.value.detail


async def test_batch_invalid_date_is_400():
    fake = FakeSupabase({COMPRESSORS_TABLE: [_compressor()]})
    with pytest.raises(HTTPException) as exc:
        await save_day_readings(request=_batch("15/01/2024", _write("c1", 10, 5)),
                                supabase_client=fake, current_user={})
    assert exc.value.status_code == 400


# ─── save_day_readings: saved rows ──────────────────────────────────────────────────

async def test_batch_saves_new_reading_and_updates_latest_totals():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 112.0, 87.0)),
                                     supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "saved"
    assert outcome["running"] == 112.0 and outcome["loaded"] == 87.0
    stored = [r for r in fake.state.tables[READINGS_TABLE] if r["date"] == "2024-01-15"][0]
    assert stored["daily_running_hours"] == 12.0
    assert stored["daily_loaded_hours"] == 7.0
    unit = fake.state.tables[COMPRESSORS_TABLE][0]
    assert unit["total_running_hours"] == 112.0 and unit["total_loaded_hours"] == 87.0


async def test_batch_update_preserves_optional_measurements():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading(id="today", date="2024-01-15",
                                  total_running_hours=108.0, total_loaded_hours=86.0)],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 110.0, 87.0)),
                                     supabase_client=fake, current_user={})
    assert result["outcomes"][0]["status"] == "saved"
    stored = [r for r in fake.state.tables[READINGS_TABLE] if r["id"] == "today"][0]
    assert stored["total_running_hours"] == 110.0
    assert stored["pressure"] == 7.5 and stored["temperature"] == 60.0
    assert stored["notes"] == "morning check"
    assert len(fake.state.tables[READINGS_TABLE]) == 1  # updated in place, not duplicated


async def test_batch_zero_change_day_is_a_valid_saved_reading():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 100.0, 80.0)),
                                     supabase_client=fake, current_user={})
    assert result["outcomes"][0]["status"] == "saved"
    stored = [r for r in fake.state.tables[READINGS_TABLE] if r["date"] == "2024-01-15"][0]
    assert stored["daily_running_hours"] == 0 and stored["daily_loaded_hours"] == 0


async def test_batch_backdated_save_recomputes_next_daily_but_not_its_totals():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor(total_running_hours=120.0, total_loaded_hours=92.0)],
        READINGS_TABLE: [
            _reading(id="prev", date="2024-01-14"),
            _reading(id="next", date="2024-01-16", total_running_hours=120.0,
                     total_loaded_hours=92.0, daily_running_hours=20.0, daily_loaded_hours=12.0),
        ],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 112.0, 87.0)),
                                     supabase_client=fake, current_user={})
    assert result["outcomes"][0]["status"] == "saved"
    nxt = [r for r in fake.state.tables[READINGS_TABLE] if r["id"] == "next"][0]
    assert nxt["daily_running_hours"] == 8.0 and nxt["daily_loaded_hours"] == 5.0
    assert nxt["total_running_hours"] == 120.0 and nxt["total_loaded_hours"] == 92.0
    unit = fake.state.tables[COMPRESSORS_TABLE][0]  # backdated: live totals untouched
    assert unit["total_running_hours"] == 120.0 and unit["total_loaded_hours"] == 92.0


# ─── save_day_readings: needs-correction rows write nothing ─────────────────────────

async def test_batch_regression_needs_correction_with_review_message():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 90.0, 70.0)),
                                     supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "needs_correction"
    assert "needs review" in outcome["message"] and "2024-01-14" in outcome["message"]
    assert len(fake.state.tables[READINGS_TABLE]) == 1


async def test_batch_loaded_increase_above_running_increase_is_not_clamped():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 105.0, 95.0)),
                                     supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "needs_correction"
    assert "exceed the hours run" in outcome["message"]
    assert len(fake.state.tables[READINGS_TABLE]) == 1  # no clamped row stored


async def test_batch_negative_and_non_finite_need_correction():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor(), _compressor(id="c2", name="Compressor B")],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(
        request=_batch("2024-01-15", _write("c1", -5.0, 0.0), _write("c2", float("inf"), 0.0)),
        supabase_client=fake, current_user={})
    assert [o["status"] for o in result["outcomes"]] == ["needs_correction", "needs_correction"]
    assert len(fake.state.tables[READINGS_TABLE]) == 1


async def test_batch_above_next_saved_reading_needs_correction():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [
            _reading(id="prev", date="2024-01-14"),
            _reading(id="next", date="2024-01-16", total_running_hours=115.0, total_loaded_hours=90.0),
        ],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 118.0, 88.0)),
                                     supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "needs_correction"
    assert "2024-01-16" in outcome["message"]
    assert len(fake.state.tables[READINGS_TABLE]) == 2


async def test_batch_unknown_compressor_needs_correction():
    fake = FakeSupabase({COMPRESSORS_TABLE: [], READINGS_TABLE: [], SERVICE_INTERVALS_TABLE: []})
    result = await save_day_readings(request=_batch("2024-01-15", _write("ghost", 10.0, 5.0)),
                                     supabase_client=fake, current_user={})
    assert result["outcomes"][0]["status"] == "needs_correction"


# ─── save_day_readings: conflicts and unconfirmed saves ─────────────────────────────

async def test_batch_stale_expected_stamp_is_a_conflict_and_writes_nothing():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [
            _reading(id="prev", date="2024-01-14"),
            _reading(id="today", date="2024-01-15", total_running_hours=108.0,
                     total_loaded_hours=86.0, updated_at="2024-01-15T10:00:00"),
        ],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(
        request=_batch("2024-01-15", _write("c1", 110.0, 87.0, expected="2024-01-15T09:00:00")),
        supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "conflict"
    stored = [r for r in fake.state.tables[READINGS_TABLE] if r["id"] == "today"][0]
    assert stored["total_running_hours"] == 108.0  # the other writer's value stands


async def test_batch_matching_expected_stamp_saves_over_existing():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [
            _reading(id="prev", date="2024-01-14"),
            _reading(id="today", date="2024-01-15", total_running_hours=108.0,
                     total_loaded_hours=86.0, updated_at="2024-01-15T10:00:00"),
        ],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(
        request=_batch("2024-01-15", _write("c1", 110.0, 87.0, expected="2024-01-15T10:00:00")),
        supabase_client=fake, current_user={})
    assert result["outcomes"][0]["status"] == "saved"


async def test_batch_db_failure_is_an_error_outcome_not_a_fake_success():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    fake.fail_once(READINGS_TABLE, "insert", "connection reset by peer")
    result = await save_day_readings(request=_batch("2024-01-15", _write("c1", 112.0, 87.0)),
                                     supabase_client=fake, current_user={})
    [outcome] = result["outcomes"]
    assert outcome["status"] == "error"
    assert "not confirmed" in outcome["message"]
    assert len(fake.state.tables[READINGS_TABLE]) == 1


async def test_batch_mixed_outcomes_in_one_save():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor(), _compressor(id="c2", name="Compressor B")],
        READINGS_TABLE: [_reading()],
        SERVICE_INTERVALS_TABLE: [],
    })
    result = await save_day_readings(
        request=_batch("2024-01-15", _write("c1", 112.0, 87.0), _write("c2", 50.0, 999.0)),
        supabase_client=fake, current_user={})
    assert [o["status"] for o in result["outcomes"]] == ["saved", "needs_correction"]


# ─── get_readings_for_month ─────────────────────────────────────────────────────────

async def test_month_payload_groups_predecessor_readings_and_completions():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [
            _reading(id="dec", date="2023-12-31", total_running_hours=92.0, total_loaded_hours=74.0),
            _reading(id="jan2", date="2024-01-02", total_running_hours=116.0, total_loaded_hours=92.0),
            _reading(id="feb", date="2024-02-01", total_running_hours=300.0, total_loaded_hours=200.0),
        ],
        SERVICE_RECORDS_TABLE: [
            {"compressor_id": "c1", "running_hours_at_service": 400.0,
             "service_type": "400 Hour Service", "is_completed": True},
            {"compressor_id": "c1", "running_hours_at_service": 800.0,
             "service_type": "800 Hour Service", "is_completed": False},
        ],
    })
    payload = await get_readings_for_month(month="2024-01", supabase_client=fake)
    assert payload["days_in_month"] == 31
    assert payload["milestones"] == [400, 800, 1000, 2000, 4000, 8000]
    [unit] = payload["units"]
    assert unit["predecessor"]["date"] == "2023-12-31"
    assert unit["predecessor"]["total_running_hours"] == 92.0
    assert [r["date"] for r in unit["readings"]] == ["2024-01-02"]  # February row excluded
    assert unit["completions"] == [{"at_hours": 400.0, "service_type": "400 Hour Service"}]


async def test_month_without_any_reading_has_null_predecessor_and_empty_lists():
    fake = FakeSupabase({
        COMPRESSORS_TABLE: [_compressor()],
        READINGS_TABLE: [],
        SERVICE_RECORDS_TABLE: [],
    })
    payload = await get_readings_for_month(month="2024-02", supabase_client=fake)
    assert payload["days_in_month"] == 29  # 2024 is a leap year
    [unit] = payload["units"]
    assert unit["predecessor"] is None
    assert unit["readings"] == [] and unit["completions"] == []


async def test_month_invalid_format_is_400():
    fake = FakeSupabase({COMPRESSORS_TABLE: []})
    with pytest.raises(HTTPException) as exc:
        await get_readings_for_month(month="2024-13-40", supabase_client=fake)
    assert exc.value.status_code == 400
