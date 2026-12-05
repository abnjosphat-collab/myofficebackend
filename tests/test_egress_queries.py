"""Regression coverage for the lightweight, scoped read paths."""

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app import egress_metrics
from app.routers import employees, leaves, overtime

USER = {"user_id": "test", "role": "admin"}
START = date(2026, 11, 13)
END = date(2026, 12, 12)


def database_with_empty_result(*filters):
    """Track every query operation without a network connection."""
    db = MagicMock()
    query = db.table.return_value
    for operation in ("select", "order", "or_", "range", *filters):
        getattr(query, operation).return_value = query
    query.execute.return_value.data = []
    return db, query


@pytest.mark.asyncio
async def test_employee_lookup_uses_a_small_projection_and_preserves_archive_flag(monkeypatch):
    db, query = database_with_empty_result()
    monkeypatch.setattr(employees, "supabase", db)
    monkeypatch.setattr(employees, "has_columns", lambda *args: True)
    monkeypatch.setattr(employees, "cache_get", AsyncMock(return_value=None))
    cache_set = AsyncMock()
    monkeypatch.setattr(employees, "cache_set", cache_set)

    await employees.get_employees(department=None, current_user=USER, view="lookup")

    columns = query.select.call_args.args[0].split(",")
    assert {"id", "employee_id", "phone", "archived", "employment_type"} <= set(columns)
    assert not {"*", "id_number", "qualifications", "address"}.intersection(columns)
    assert cache_set.call_args.kwargs["ttl"] == 300


@pytest.mark.asyncio
async def test_overtime_filters_period_before_reading_a_single_page(monkeypatch):
    db, query = database_with_empty_result("gte", "lte")
    monkeypatch.setattr(overtime, "supabase", db)
    monkeypatch.setattr(overtime, "has_columns", lambda *args: True)

    await overtime.get_overtime(current_user=USER, start_date=START, end_date=END, limit=50, offset=50)

    query.gte.assert_called_once_with("date", "2026-11-13")
    query.lte.assert_called_once_with("date", "2026-12-12")
    query.range.assert_called_once_with(50, 99)
    query.execute.assert_called_once()


@pytest.mark.asyncio
async def test_leave_period_includes_records_crossing_either_boundary(monkeypatch):
    db, query = database_with_empty_result("gte", "lte")
    monkeypatch.setattr(leaves, "supabase", db)

    await leaves.get_leaves(current_user=USER, start_date=START, end_date=END)

    query.gte.assert_called_once_with("end_date", "2026-11-13")
    query.lte.assert_called_once_with("start_date", "2026-12-12")
    query.execute.assert_called_once()


def test_egress_metrics_record_size_without_the_query_or_reading_the_body(monkeypatch):
    monkeypatch.setattr(egress_metrics, "_counts", {})
    request = httpx.Request("GET", "https://example.invalid/rest/v1/employees?id=eq.private")
    response = httpx.Response(200, request=request, headers={"content-length": "400"})
    egress_metrics.record_postgrest_response(response)

    assert egress_metrics._counts == {
        "employees": {"responses": 1, "known_bytes": 400, "unknown_size_responses": 0},
    }
