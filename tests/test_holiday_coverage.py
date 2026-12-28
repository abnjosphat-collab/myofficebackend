# tests/test_holiday_coverage.py — confirming a holiday staffing plan is a
# plan fact only: one confirmation per person per date, Personnel-validated,
# duplicate refused, and nothing here creates hours or attendance.
import pytest
from fastapi import HTTPException

import app.routers.holiday_coverage as hc
from app.routers.holiday_coverage import CoverageConfirmCreate, confirm_coverage

USER = {"user_id": "u-1", "email": "sup@x.com", "name": "Supervisor", "role": "manager"}
PERSON = {"employee_id": "E7", "first_name": "Ann", "last_name": "Alpha", "name": ""}


class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, table_name, state):
        self.table_name = table_name
        self.state = state
        self._op = "select"
        self._payload = None

    def select(self, *_a, **_k): self._op = "select"; return self
    def eq(self, *_a, **_k): return self
    def limit(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def insert(self, data): self._op = "insert"; self._payload = data; return self
    def delete(self): self._op = "delete"; return self

    def execute(self):
        self.state["calls"].append({"table": self.table_name, "op": self._op, "payload": self._payload})
        queue = self.state["responses"].get(self.table_name, [])
        if not queue:
            raise AssertionError(f"no canned response left for '{self.table_name}'")
        return _Resp(queue.pop(0))


class _FakeSupabase:
    def __init__(self, state): self.state = state
    def table(self, name): return _FakeQuery(name, self.state)


@pytest.fixture
def fake(monkeypatch):
    state = {"responses": {}, "calls": []}
    monkeypatch.setattr(hc, "supabase", _FakeSupabase(state))
    return state


async def test_confirming_coverage_records_who_and_when(fake):
    fake["responses"] = {
        "employees": [[PERSON]],
        "holiday_coverage_confirmations": [[], [{"id": 1, "employee_id": "E7", "coverage_date": "2026-12-25"}]],
    }
    out = await confirm_coverage(
        CoverageConfirmCreate(coverage_date="2026-12-25", employee_id="E7", section="Electrical"),
        current_user=USER,
    )
    assert out["id"] == 1
    insert = [c for c in fake["calls"] if c["op"] == "insert"][0]["payload"]
    assert insert["employee_name"] == "Ann Alpha"
    assert insert["confirmed_by"] == "Supervisor"
    assert insert["coverage_date"] == "2026-12-25"
    assert "hours" not in insert  # a plan confirmation never creates hours or attendance


async def test_duplicate_confirmation_is_refused(fake):
    fake["responses"] = {
        "employees": [[PERSON]],
        "holiday_coverage_confirmations": [[{"id": 9}]],
    }
    with pytest.raises(HTTPException) as exc:
        await confirm_coverage(
            CoverageConfirmCreate(coverage_date="2026-12-25", employee_id="E7"),
            current_user=USER,
        )
    assert exc.value.status_code == 409
    assert [c for c in fake["calls"] if c["op"] == "insert"] == []


async def test_unknown_employee_is_refused(fake):
    fake["responses"] = {"employees": [[]]}
    with pytest.raises(HTTPException) as exc:
        await confirm_coverage(
            CoverageConfirmCreate(coverage_date="2026-12-25", employee_id="NOPE"),
            current_user=USER,
        )
    assert exc.value.status_code == 422
    assert [c for c in fake["calls"] if c["op"] == "insert"] == []


async def test_bad_date_is_refused_before_any_write(fake):
    with pytest.raises(HTTPException) as exc:
        await confirm_coverage(
            CoverageConfirmCreate(coverage_date="25/12/2026", employee_id="E7"),
            current_user=USER,
        )
    assert exc.value.status_code == 422
    assert fake["calls"] == []
