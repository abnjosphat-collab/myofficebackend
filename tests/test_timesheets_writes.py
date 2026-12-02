# tests/test_timesheets_writes.py — N04 atomic writes + N07 server-side filters.
#
# Covers the write contracts the NEC grid depends on: POST create-if-absent
# (identical repeat replays as `duplicate`, a different base on the same
# employee/day conflicts as 409 with the current row), PATCH atomic
# version-qualified writes (stale 409, deleted 404), and the optional
# start_date/end_date overlap bounds on leaves/overtime plus the optional
# employment_type slicer on employees. All existing tests keep passing
# unchanged; the behavior they pin down (silent overwrite on POST) is exactly
# what N04 replaces — see the note on the conflicting-legacy-test below.

from datetime import date

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

import app.routers.timesheets as ts_mod
import app.routers.leaves as leaves_mod
import app.routers.overtime as ot_mod
import app.routers.employees as emp_mod
from app.routers.timesheets import (
    TimesheetEntryCreate, TimesheetEntryUpdate,
    create_timesheet_entry, update_timesheet_entry,
)
from app.routers.leaves import get_leaves
from app.routers.overtime import get_overtime
from app.routers.employees import get_employees


# ─── Recording fake supabase ─────────────────────────────────────────────────

class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    """Chainable fake honoring scripted select/update sequences so a test can
    stage a concurrent change or delete between two reads."""

    def __init__(self, table_name, state, cfg):
        self.table_name = table_name
        self.state = state
        self._cfg = cfg
        self._filters = []
        self._payload = None
        self._op = "select"

    def select(self, *a, **k): return self
    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self
    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self
    def lte(self, col, val):
        self._filters.append(("lte", col, val))
        return self
    def or_(self, *a, **k):
        self._filters.append(("or_", a[0] if a else None))
        return self
    def in_(self, *a, **k): return self
    def order(self, *a, **k): return self
    def range(self, start, end): return self
    def limit(self, *a, **k): return self
    def insert(self, data):
        self._op = "insert"
        self._payload = data
        return self
    def update(self, data):
        self._op = "update"
        self._payload = data
        return self
    def delete(self):
        self._op = "delete"
        return self

    def _scripted(self, key, default):
        seq = self._cfg.get(key)
        if seq is None:
            return default
        idx = self.state.setdefault(key + "_idx", 0)
        self.state[key + "_idx"] = idx + 1
        return seq[min(idx, len(seq) - 1)]

    def execute(self):
        self.state.setdefault("calls", []).append(
            {"table": self.table_name, "op": self._op,
             "filters": list(self._filters), "payload": self._payload}
        )
        if self._op == "insert":
            default = [{"id": 5, **(self._payload or {})}]
            return _Resp(self._scripted("insert_returns", default))
        if self._op == "update":
            default = [{"id": 1, **(self._payload or {})}]
            return _Resp(self._scripted("update_returns", default))
        if self._op == "delete":
            return _Resp([])
        return _Resp(self._scripted("select_returns", []))


class _FakeSupabase:
    def __init__(self, state, cfg):
        self.state = state
        self.cfg = cfg

    def table(self, name):
        return _FakeQuery(name, self.state, self.cfg.get(name, {}))


def _patch(monkeypatch, module, cfg):
    state = {"calls": []}
    monkeypatch.setattr(module, "supabase", _FakeSupabase(state, cfg))
    return state


USER = {"user_id": "u1"}


def _entry(**overrides):
    base = dict(employee_id=7, date="2026-11-22", regular_hours=10, total_hours=10)
    base.update(overrides)
    return TimesheetEntryCreate(**base)


def _saved_row(entry: TimesheetEntryCreate, row_id=9, **overrides):
    """The database row a completed insert of `entry` would have produced."""
    dump = entry.model_dump()
    dump["date"] = dump["date"].isoformat()
    row = {"id": row_id, **dump, "overtime_periods": "[]",
           "created_at": "2026-11-22T08:00:00", "updated_at": "2026-11-22T08:00:00"}
    row.update(overrides)
    return row


# ─── POST create-if-absent ───────────────────────────────────────────────────

async def test_post_identical_repeat_replays_without_writing(monkeypatch):
    entry = _entry()
    state = _patch(monkeypatch, ts_mod, {"timesheets": {"select_returns": [[_saved_row(entry)]]}})
    result = await create_timesheet_entry(entry, current_user=USER)
    assert result["action"] == "duplicate"
    assert result["data"]["id"] == 9
    assert result["data"]["regular_hours"] == 10
    assert [c for c in state["calls"] if c["op"] in ("insert", "update")] == []


async def test_post_different_base_on_existing_row_conflicts_with_current_row(monkeypatch):
    entry = _entry()
    existing = _saved_row(entry, regular_hours=4, total_hours=4)
    state = _patch(monkeypatch, ts_mod, {"timesheets": {"select_returns": [[existing]]}})
    result = await create_timesheet_entry(entry, current_user=USER)
    assert isinstance(result, JSONResponse)
    assert result.status_code == 409
    import json
    body = json.loads(result.body.decode())
    assert "different values" in body["detail"]
    assert body["current"]["id"] == 9
    assert body["current"]["regular_hours"] == 4
    assert [c for c in state["calls"] if c["op"] in ("insert", "update")] == []


async def test_post_creates_when_absent(monkeypatch):
    entry = _entry()
    state = _patch(monkeypatch, ts_mod, {"timesheets": {"select_returns": [[]]}})
    result = await create_timesheet_entry(entry, current_user=USER)
    assert result["action"] == "created"
    assert [c for c in state["calls"] if c["op"] == "insert"] != []


async def test_post_lost_response_retry_replays_single_insert(monkeypatch):
    """The client posts, the response is lost, it retries the same payload:
    one insert total, the retry replays the saved row as a duplicate."""
    entry = _entry()
    state_holder = {}

    recorded = {}

    class _ReplaySupabase(_FakeSupabase):
        def table(self, name):
            q = _FakeQuery(name, state_holder["state"], {})
            orig_execute = q.execute

            def execute():
                if q._op == "select" and name == "timesheets":
                    if not recorded.get("inserted"):
                        recorded["inserted"] = False
                        state_holder["state"].setdefault("calls", []).append(
                            {"table": name, "op": "select", "filters": [], "payload": None})
                        return _Resp([])
                    state_holder["state"].setdefault("calls", []).append(
                        {"table": name, "op": "select", "filters": [], "payload": None})
                    return _Resp([dict(recorded["row"])])
                if q._op == "insert" and name == "timesheets":
                    row = {"id": 11, **(q._payload or {}),
                           "created_at": "t", "updated_at": "t"}
                    recorded["inserted"] = True
                    recorded["row"] = row
                    state_holder["state"].setdefault("calls", []).append(
                        {"table": name, "op": "insert", "filters": [], "payload": q._payload})
                    return _Resp([dict(row)])
                return orig_execute()
            q.execute = execute
            return q

    state_holder["state"] = {"calls": []}
    monkeypatch.setattr(ts_mod, "supabase", _ReplaySupabase(state_holder["state"], {}))
    first = await create_timesheet_entry(entry, current_user=USER)
    second = await create_timesheet_entry(entry, current_user=USER)
    assert first["action"] == "created"
    assert second["action"] == "duplicate"
    assert second["data"]["id"] == 11
    inserts = [c for c in state_holder["state"]["calls"] if c["op"] == "insert"]
    assert len(inserts) == 1


# ─── PATCH atomic version-qualified write ────────────────────────────────────

_STAMP = "2026-11-22T08:00:00+00:00"

async def test_patch_write_carries_opened_version_in_its_filter(monkeypatch):
    existing = {"id": 3, "employee_id": 7, "updated_at": _STAMP}
    state = _patch(monkeypatch, ts_mod, {
        "timesheets": {
            "select_returns": [[existing]],
            "update_returns": [[{**existing, "notes": "Late start", "overtime_periods": "[]"}]],
        },
    })
    result = await update_timesheet_entry(
        3, TimesheetEntryUpdate(notes="Late start", expected_updated_at=_STAMP), current_user=USER)
    assert result["notes"] == "Late start"
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert ("eq", "id", 3) in update_calls[0]["filters"]
    assert ("eq", "updated_at", _STAMP) in update_calls[0]["filters"]


async def test_patch_change_between_read_and_write_is_409(monkeypatch):
    """Pre-check passed, but someone saved between our read and our write: the
    version filter matched zero rows and the re-read still finds the row."""
    existing = {"id": 3, "employee_id": 7, "updated_at": _STAMP}
    changed = {"id": 3, "employee_id": 7, "updated_at": "2026-11-22T09:00:00+00:00",
               "notes": "theirs"}
    state = _patch(monkeypatch, ts_mod, {
        "timesheets": {"select_returns": [[existing], [changed]], "update_returns": [[]]},
    })
    with pytest.raises(HTTPException) as exc_info:
        await update_timesheet_entry(
            3, TimesheetEntryUpdate(notes="mine", expected_updated_at=_STAMP), current_user=USER)
    assert exc_info.value.status_code == 409
    assert "Someone else changed" in exc_info.value.detail
    assert [c for c in state["calls"] if c["op"] == "update"] != []


async def test_patch_delete_between_read_and_write_is_404(monkeypatch):
    existing = {"id": 3, "employee_id": 7, "updated_at": _STAMP}
    _patch(monkeypatch, ts_mod, {
        "timesheets": {"select_returns": [[existing], []], "update_returns": [[]]},
    })
    with pytest.raises(HTTPException) as exc_info:
        await update_timesheet_entry(
            3, TimesheetEntryUpdate(notes="mine", expected_updated_at=_STAMP), current_user=USER)
    assert exc_info.value.status_code == 404


async def test_patch_unknown_id_is_404(monkeypatch):
    _patch(monkeypatch, ts_mod, {"timesheets": {"select_returns": [[]]}})
    with pytest.raises(HTTPException) as exc_info:
        await update_timesheet_entry(999, TimesheetEntryUpdate(notes="x"), current_user=USER)
    assert exc_info.value.status_code == 404


# ─── N07 list filters ────────────────────────────────────────────────────────

async def test_get_leaves_applies_overlap_window_and_keeps_existing_filters(monkeypatch):
    state = _patch(monkeypatch, leaves_mod, {"leaves": {"select_returns": [[]]}})
    result = await get_leaves(status="pending", start_date=date(2026, 11, 13),
                              end_date=date(2026, 12, 12), current_user=USER)
    assert result == []
    filters = state["calls"][0]["filters"]
    assert ("eq", "status", "pending") in filters
    assert ("gte", "end_date", "2026-11-13") in filters
    assert ("lte", "start_date", "2026-12-12") in filters


async def test_get_leaves_without_dates_reads_everything_as_before(monkeypatch):
    state = _patch(monkeypatch, leaves_mod, {"leaves": {"select_returns": [[]]}})
    await get_leaves(start_date=None, end_date=None, current_user=USER)
    assert [f for f in state["calls"][0]["filters"] if f[0] in ("gte", "lte")] == []


async def test_get_overtime_applies_work_date_bounds_and_keeps_existing_filters(monkeypatch):
    state = _patch(monkeypatch, ot_mod, {"overtime": {"select_returns": [[
        {"id": 1, "date": "2026-11-22", "spares_used": "[]"}]]}})
    result = await get_overtime(status="pending", start_date=date(2026, 11, 13),
                                end_date=date(2026, 12, 12), current_user=USER)
    assert len(result) == 1
    assert result[0]["spares_used"] == []
    filters = state["calls"][0]["filters"]
    assert ("eq", "status", "pending") in filters
    assert ("gte", "date", "2026-11-13") in filters
    assert ("lte", "date", "2026-12-12") in filters


async def test_get_overtime_without_dates_reads_everything_as_before(monkeypatch):
    state = _patch(monkeypatch, ot_mod, {"overtime": {"select_returns": [[]]}})
    await get_overtime(start_date=None, end_date=None, current_user=USER)
    assert [f for f in state["calls"][0]["filters"] if f[0] in ("gte", "lte")] == []


async def test_get_employees_filters_employment_type(monkeypatch):
    rows = [{"id": 1, "employee_id": "C0226", "first_name": "A",
             "last_name": "B", "employment_type": "NEC"}]
    state = _patch(monkeypatch, emp_mod, {"employees": {"select_returns": [rows]}})
    result = await get_employees(employment_type="NEC", current_user=USER)
    assert [r["employee_id"] for r in result] == ["C0226"]
    assert ("eq", "employment_type", "NEC") in state["calls"][0]["filters"]


async def test_get_employees_without_employment_type_reads_everything_as_before(monkeypatch):
    rows = [{"id": 1, "employee_id": "C0226", "first_name": "A", "last_name": "B"}]
    state = _patch(monkeypatch, emp_mod, {"employees": {"select_returns": [rows]}})
    await get_employees(employment_type=None, current_user=USER)
    assert all(not (f[0] == "eq" and f[1] == "employment_type")
               for f in state["calls"][0]["filters"])
