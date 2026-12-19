# tests/test_employees_crud.py — the six handlers left uncovered after
# test_employees_date_conversion.py (the _dates_to_db/_dates_from_db helpers) and
# test_employees_search.py (search_employees's field routing): employees_health,
# get_employees, get_employee, create_employee, update_employee, delete_employee.
# Covers the duplicate-employee_id guard on create, the employee_id-can-change-but-
# not-collide guard on update, the "Unknown" name fallback on delete, and every
# handler's generic-exception -> 500 path. Uses the sanctioned "call the route
# coroutine directly against a fake supabase client" recipe (documents.py's
# call-recording variant), with an explicit response queue since employees.py issues
# more than one distinct select against the same table per request (existence check,
# then employee_id clash check).

from datetime import date

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app.routers.employees as emp_mod
from app.routers.employees import (
    Employee,
    employees_health, get_employees, get_employee,
    create_employee, update_employee, delete_employee,
)


# ─── Broken-redis fixture: get_employees is wrapped in @cached — keep it fast and
# deterministic without a real local Redis. ─────────────────────────────────────────

class _BrokenRedis:
    async def get(self, *a, **k): raise ConnectionError("no redis in tests")
    async def set(self, *a, **k): raise ConnectionError("no redis in tests")
    async def sadd(self, *a, **k): raise ConnectionError("no redis in tests")
    async def smembers(self, *a, **k): raise ConnectionError("no redis in tests")
    async def delete(self, *a, **k): raise ConnectionError("no redis in tests")


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    from app import cache as cache_mod
    monkeypatch.setattr(cache_mod, "redis_client", _BrokenRedis())


# ─── Fake supabase: records every call and serves responses off a queue, one per
# execute() call in the order the handler issues them. ──────────────────────────────

class _Resp:
    def __init__(self, data):
        self.data = data


class _RaisingResp:
    """Placeholder queue entry that makes execute() raise instead of return."""
    def __init__(self, exc):
        self.exc = exc


class _FakeQuery:
    def __init__(self, table_name, calls, queue):
        self.table_name = table_name
        self._calls = calls
        self._queue = queue
        self._filters = []
        self._op = "select"
        self._payload = None

    def select(self, *a, **k): return self
    def eq(self, col, val): self._filters.append(("eq", col, val)); return self
    def neq(self, col, val): self._filters.append(("neq", col, val)); return self
    def ilike(self, col, val): self._filters.append(("ilike", col, val)); return self
    def or_(self, expr): self._filters.append(("or_", expr)); return self
    def limit(self, n): return self
    def order(self, *a, **k): return self
    def range(self, start, end): self._range = (start, end); return self

    def insert(self, data):
        self._op = "insert"; self._payload = data; return self

    def update(self, data):
        self._op = "update"; self._payload = data; return self

    def delete(self):
        self._op = "delete"; return self

    def execute(self):
        self._calls.append({
            "table": self.table_name, "op": self._op,
            "filters": list(self._filters), "payload": self._payload,
        })
        item = self._queue.pop(0)
        if isinstance(item, _RaisingResp):
            raise item.exc
        return _Resp(item)


class _FakeSupabase:
    def __init__(self, calls, queue):
        self._calls = calls
        self._queue = queue

    def table(self, name):
        return _FakeQuery(name, self._calls, self._queue)


@pytest.fixture
def patch_supabase(monkeypatch):
    def _patch(responses):
        monkeypatch.setattr(emp_mod, "has_columns", lambda *_: False)
        calls = []
        monkeypatch.setattr(emp_mod, "supabase", _FakeSupabase(calls, list(responses)))
        return calls
    return _patch


def test_employee_id_validator_collapses_blank_to_empty_string():
    # The mine number is optional at registration: blank collapses to ''
    # (never NULL) instead of raising.
    assert _employee(employee_id="   ").employee_id == ""
    assert _employee(employee_id="").employee_id == ""
    assert _employee(employee_id=None).employee_id == ""


def test_employee_id_validator_strips_and_uppercases():
    e = _employee(employee_id=" c1165 ")
    assert e.employee_id == "C1165"


def test_employee_id_validator_rejects_ids_without_letters_or_digits():
    for bad in [".............", "...", "---", "   ...   "]:
        with pytest.raises(ValidationError):
            _employee(employee_id=bad)
    assert _employee(employee_id="TBA03").employee_id == "TBA03"
    assert _employee(employee_id="PM365").employee_id == "PM365"
    assert _employee(employee_id="EMP-042").employee_id == "EMP-042"


def test_email_validator_allows_missing_and_blank():
    assert _employee().email is None
    assert _employee(email="").email is None
    assert _employee(email="   ").email is None


def test_email_validator_trims_a_plain_address():
    assert _employee(email="  Ann@Example.com ").email == "Ann@Example.com"


def test_email_validator_rejects_non_addresses():
    for bad in ("not-an-email", "a@b", "@x.com", "a b@c.com"):
        with pytest.raises(Exception):
            _employee(email=bad)


def _employee(**overrides):
    base = dict(
        employee_id="C1165",
        first_name="John",
        last_name="Doe",
        id_number="ID123",
        date_of_engagement=date(2020, 1, 1),
        designation="Technician",
    )
    base.update(overrides)
    return Employee(**base)


# ─── employees_health ───────────────────────────────────────────────────────────────

async def test_health_reports_healthy_on_success(patch_supabase):
    patch_supabase([[{"id": 1}]])
    result = await employees_health()
    assert result == {"status": "healthy", "service": "employees", "database": "connected"}


async def test_health_reports_503_on_db_failure(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("db down"))])
    with pytest.raises(HTTPException) as exc:
        await employees_health()
    assert exc.value.status_code == 503
    assert "db down" not in str(exc.value.detail)  # status only, no exception text


# ─── get_employees ───────────────────────────────────────────────────────────────────

async def test_get_employees_converts_dates_on_every_row(patch_supabase):
    patch_supabase([[
        {"id": 1, "date_of_engagement": "2020-03-15"},
        {"id": 2, "date_of_engagement": "2021-06-01"},
    ]])
    result = await get_employees()
    assert result[0]["date_of_engagement"] == date(2020, 3, 15)
    assert result[1]["date_of_engagement"] == date(2021, 6, 1)


async def test_get_employees_empty_rows_is_empty_list(patch_supabase):
    patch_supabase([[]])
    assert await get_employees() == []


async def test_get_employees_pages_past_postgrest_default(patch_supabase):
    first = [{"id": i, "employee_id": f"E{i}", "date_of_engagement": None} for i in range(1000)]
    last = [{"id": 1000, "employee_id": "E1000", "date_of_engagement": None}]
    patch_supabase([first, last])
    result = await get_employees()
    assert len(result) == 1001
    assert result[-1]["id"] == 1000


async def test_get_employees_db_failure_is_500(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("boom"))])
    with pytest.raises(HTTPException) as exc:
        await get_employees()
    assert exc.value.status_code == 500


# ─── get_employee ────────────────────────────────────────────────────────────────────

async def test_get_employee_found_converts_dates(patch_supabase):
    patch_supabase([[{"id": 5, "date_of_engagement": "2019-11-20"}]])
    result = await get_employee(5)
    assert result["date_of_engagement"] == date(2019, 11, 20)


async def test_get_employee_not_found_is_404(patch_supabase):
    patch_supabase([[]])
    with pytest.raises(HTTPException) as exc:
        await get_employee(999)
    assert exc.value.status_code == 404
    assert "999" in exc.value.detail


async def test_get_employee_db_failure_is_500(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("boom"))])
    with pytest.raises(HTTPException) as exc:
        await get_employee(5)
    assert exc.value.status_code == 500


# ─── create_employee ─────────────────────────────────────────────────────────────────

async def test_create_employee_rejects_duplicate_employee_id(patch_supabase):
    calls = patch_supabase([[{"id": 1}]])  # clash check returns a match
    with pytest.raises(HTTPException) as exc:
        await create_employee(_employee(), current_user={"user_id": "u1"})
    assert exc.value.status_code == 400
    assert "C1165" in exc.value.detail
    # Only the clash-check select happened, no insert.
    assert all(c["op"] == "select" for c in calls)


async def test_create_employee_succeeds_and_converts_dates_back(patch_supabase):
    calls = patch_supabase([
        [],  # clash check: no existing row
        [{"id": 10, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
    ])
    result = await create_employee(_employee(), current_user={"user_id": "u1"})
    assert result["id"] == 10
    assert result["date_of_engagement"] == date(2020, 1, 1)

    insert_call = [c for c in calls if c["op"] == "insert"][0]
    # date_of_engagement must be sent to Supabase as an ISO string, not a date object.
    assert insert_call["payload"]["date_of_engagement"] == "2020-01-01"


async def test_create_employee_no_rows_returned_is_500(patch_supabase):
    patch_supabase([
        [],  # no clash
        [],  # insert "succeeds" but Supabase returns nothing
    ])
    with pytest.raises(HTTPException) as exc:
        await create_employee(_employee(), current_user={"user_id": "u1"})
    assert exc.value.status_code == 500


async def test_create_employee_db_failure_is_500(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("boom"))])
    with pytest.raises(HTTPException) as exc:
        await create_employee(_employee(), current_user={"user_id": "u1"})
    assert exc.value.status_code == 500


# ─── update_employee ─────────────────────────────────────────────────────────────────

async def test_update_employee_not_found_is_404(patch_supabase):
    patch_supabase([[]])
    with pytest.raises(HTTPException) as exc:
        await update_employee(999, _employee(), current_user={"user_id": "u1"})
    assert exc.value.status_code == 404


async def test_update_employee_same_employee_id_skips_clash_check(patch_supabase):
    calls = patch_supabase([
        # existence check: same employee_id and an unchanged person, so nothing follows either
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],  # update
    ])
    result = await update_employee(5, _employee(employee_id="C1165"), current_user={"user_id": "u1"})
    assert result["id"] == 5
    # No clash-check select fired (only existence-select + update = 2 calls).
    assert len(calls) == 2


async def test_update_employee_changed_id_rejects_collision(patch_supabase):
    patch_supabase([
        [{"id": 5, "employee_id": "OLD_ID"}],   # existence check
        [{"id": 7}],                             # clash check finds another employee
    ])
    with pytest.raises(HTTPException) as exc:
        await update_employee(5, _employee(employee_id="NEW_ID"), current_user={"user_id": "u1"})
    assert exc.value.status_code == 400
    assert "NEW_ID" in exc.value.detail


async def test_update_employee_changed_id_succeeds_when_unique(patch_supabase):
    patch_supabase([
        [{"id": 5, "employee_id": "OLD_ID", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],  # existence check
        [],                                     # clash check: no collision
        [{"id": 5, "employee_id": "NEW_ID", "date_of_engagement": "2020-01-01"}],  # update
        [], [], [],                             # the new id is carried into overtime, leaves and PPE
    ])
    result = await update_employee(5, _employee(employee_id="NEW_ID"), current_user={"user_id": "u1"})
    assert result["employee_id"] == "NEW_ID"


async def test_update_employee_no_rows_returned_is_500(patch_supabase):
    patch_supabase([
        [{"id": 5, "employee_id": "C1165"}],
        [],  # update "succeeds" but returns nothing
    ])
    with pytest.raises(HTTPException) as exc:
        await update_employee(5, _employee(employee_id="C1165"), current_user={"user_id": "u1"})
    assert exc.value.status_code == 500


async def test_update_employee_db_failure_is_500(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("boom"))])
    with pytest.raises(HTTPException) as exc:
        await update_employee(5, _employee(), current_user={"user_id": "u1"})
    assert exc.value.status_code == 500


async def test_update_employee_persists_section_and_invalidates_cache(patch_supabase, monkeypatch):
    # The Personnel round-trip behind the Matangira report: a section edit must reach the
    # update payload, and the 60 s employees cache must be dropped so the next list is fresh.
    calls = patch_supabase([
        [{"id": 38839, "employee_id": "TBA34", "archived": False, "first_name": "John", "last_name": "Doe",
          "designation": "Clerk", "department": None, "section": "Underground"}],
        [{"id": 38839, "employee_id": "TBA34", "section": "Management", "date_of_engagement": "2020-01-01"}],
        [],  # the new section follows into the PPE copies
    ])
    invalidated = []

    async def _record(namespace):
        invalidated.append(namespace)

    monkeypatch.setattr(emp_mod, "invalidate_namespace", _record)
    result = await update_employee(
        38839, _employee(employee_id="TBA34", designation="Clerk", section="Management"),
        current_user={"user_id": "u1"},
    )
    update_call = next(c for c in calls if c["op"] == "update")
    assert update_call["payload"]["section"] == "Management"
    assert invalidated == ["employees"]
    assert result["section"] == "Management"


async def test_update_employee_stale_expectation_is_409_and_saves_nothing(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "archived": False, "updated_at": "2026-10-01T00:00:00+00:00"}],
    ])
    with pytest.raises(HTTPException) as exc:
        await update_employee(5, _employee(expected_updated_at="2020-01-01T00:00:00+00:00"), current_user={"user_id": "u1"})
    assert exc.value.status_code == 409
    assert "Someone else changed" in exc.value.detail
    assert [c["op"] for c in calls] == ["select"]


async def test_update_employee_matching_expectation_saves_and_restamps(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "archived": False, "updated_at": "2026-10-01T00:00:00+00:00",
          "first_name": "John", "last_name": "Doe", "designation": "Technician", "department": None, "section": None}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
    ])
    await update_employee(5, _employee(expected_updated_at="2026-10-01T00:00:00+00:00"), current_user={"user_id": "u1"})
    update_call = next(c for c in calls if c["op"] == "update")
    assert "expected_updated_at" not in update_call["payload"]
    assert update_call["payload"]["updated_at"] != "2026-10-01T00:00:00+00:00"


async def test_create_employee_ignores_an_expectation(patch_supabase):
    calls = patch_supabase([
        [],
        [{"id": 10, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
    ])
    await create_employee(_employee(expected_updated_at="t0"), current_user={"user_id": "u1"})
    insert_call = next(c for c in calls if c["op"] == "insert")
    assert "expected_updated_at" not in insert_call["payload"]


# ─── delete_employee ─────────────────────────────────────────────────────────────────

async def test_delete_employee_not_found_is_404(patch_supabase):
    patch_supabase([[]])
    with pytest.raises(HTTPException) as exc:
        await delete_employee(999, current_user={"user_id": "u1", "role": "manager"})
    assert exc.value.status_code == 404


async def test_delete_employee_success_reports_name_and_id(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe"}],
        [], [], [],  # no overtime, leave or PPE records use this person
        None,  # delete().execute() response, unused by the handler
    ])
    result = await delete_employee(5, current_user={"user_id": "u1", "role": "manager"})
    assert result == {"success": True, "detail": "John Doe (C1165) deleted", "deleted_id": 5}
    assert any(c["op"] == "delete" for c in calls)


async def test_delete_employee_blank_name_falls_back_to_unknown(patch_supabase):
    patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "", "last_name": ""}],
        [], [], [],
        None,
    ])
    result = await delete_employee(5, current_user={"user_id": "u1", "role": "manager"})
    assert result["detail"] == "Unknown (C1165) deleted"


async def test_delete_employee_db_failure_is_500(patch_supabase):
    patch_supabase([_RaisingResp(RuntimeError("boom"))])
    with pytest.raises(HTTPException) as exc:
        await delete_employee(5, current_user={"user_id": "u1", "role": "manager"})
    assert exc.value.status_code == 500


# ─── history follows the person ────────────────────────────────────────────────────────────────────────────────────

async def test_changing_the_employee_id_carries_overtime_leave_and_ppe_with_it(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "OLD_ID", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}], [],
        [{"id": 5, "employee_id": "NEW_ID", "date_of_engagement": "2020-01-01"}],
        [], [], [],
    ])
    await update_employee(5, _employee(employee_id="NEW_ID"), current_user={"user_id": "u1"})
    follow = [c for c in calls if c["op"] == "update" and c["payload"] == {"employee_id": "NEW_ID"}]
    assert [c["table"] for c in follow] == ["overtime", "leaves", "ppe_records"]
    assert all(("eq", "employee_id", "OLD_ID") in c["filters"] for c in follow)


async def test_a_name_or_designation_change_rewrites_the_copies_everywhere(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
        [], [], [],
    ])
    await update_employee(
        5, _employee(first_name="Jonathan", designation="Senior Technician"), current_user={"user_id": "u1"})
    follow = [c for c in calls if c["op"] == "update" and c["table"] != "employees"]
    assert [(c["table"], c["payload"]) for c in follow] == [
        ("overtime", {"employee_name": "Jonathan Doe", "position": "Senior Technician"}),
        ("leaves", {"employee_name": "Jonathan Doe", "position": "Senior Technician"}),
        ("ppe_records", {"employee_name": "Jonathan Doe", "position": "Senior Technician"}),
    ]
    assert all(("eq", "employee_id", "C1165") in c["filters"] for c in follow)


async def test_a_department_change_reaches_overtime_and_ppe_but_not_leaves(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": "Ops", "section": None}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
        [], [],
    ])
    await update_employee(5, _employee(department="Engineering"), current_user={"user_id": "u1"})
    follow = [c for c in calls if c["op"] == "update" and c["table"] != "employees"]
    assert [(c["table"], c["payload"]) for c in follow] == [
        ("overtime", {"department": "Engineering"}),
        ("ppe_records", {"department": "Engineering"}),
    ]


async def test_a_section_change_reaches_only_the_ppe_copies(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": "Mechanical"}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
        [],
    ])
    await update_employee(5, _employee(section="Electrical"), current_user={"user_id": "u1"})
    follow = [c for c in calls if c["op"] == "update" and c["table"] != "employees"]
    assert [(c["table"], c["payload"]) for c in follow] == [("ppe_records", {"mine_section": "Electrical"})]


async def test_a_rename_and_a_name_change_follow_together(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "OLD_ID", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],
        [],
        [{"id": 5, "employee_id": "NEW_ID", "date_of_engagement": "2020-01-01"}],
        [], [], [], [], [], [],
    ])
    await update_employee(5, _employee(employee_id="NEW_ID", last_name="Doe-Smith"), current_user={"user_id": "u1"})
    follow = [c for c in calls if c["op"] == "update" and c["table"] != "employees"]
    moved = [c for c in follow if c["payload"] == {"employee_id": "NEW_ID"}]
    assert [c["table"] for c in moved] == ["overtime", "leaves", "ppe_records"]
    assert all(("eq", "employee_id", "OLD_ID") in c["filters"] for c in moved)
    renamed = [c for c in follow if "employee_name" in c["payload"]]
    assert [c["table"] for c in renamed] == ["overtime", "leaves", "ppe_records"]
    assert all(c["payload"]["employee_name"] == "John Doe-Smith" for c in renamed)
    # Copies follow the OLD identity first (rows still sit under OLD_ID), then
    # the id re-point moves them (owner, 19 Dec 2026).
    assert all(("eq", "employee_id", "OLD_ID") in c["filters"] for c in renamed)


async def test_whitespace_only_edits_follow_nothing(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": "Ops", "section": None}],
        [{"id": 5, "employee_id": "C1165", "date_of_engagement": "2020-01-01"}],
    ])
    await update_employee(5, _employee(designation="  Technician ", department="Ops "), current_user={"user_id": "u1"})
    assert [c for c in calls if c["table"] != "employees"] == []


async def test_an_employee_with_records_cannot_be_deleted(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe"}],
        [{"id": 77}],   # overtime uses this person
        [], [],
    ])
    with pytest.raises(HTTPException) as exc:
        await delete_employee(5, current_user={"user_id": "u1", "role": "manager"})
    assert exc.value.status_code == 409 and "Archive the employee instead" in exc.value.detail
    assert not any(c["op"] == "delete" for c in calls)


def test_names_are_trimmed_and_single_spaced():
    e = _employee(first_name=" Tafadzwa ", last_name="Stanley   Musevenzo")
    assert e.first_name == "Tafadzwa" and e.last_name == "Stanley Musevenzo"


def test_a_blank_name_is_refused():
    with pytest.raises(Exception):
        _employee(first_name="   ")


# ─── input validation port: optional IDs, name case, phone caps ───────────────

def test_id_number_is_optional_and_collapses_blank():
    assert _employee(id_number="").id_number == ""
    assert _employee(id_number="   ").id_number == ""
    assert _employee(id_number=None).id_number == ""


def test_id_number_is_normalised_never_rejected():
    assert _employee(id_number="21 - 275641 v21").id_number == "21-275641-V21"
    assert _employee(id_number="63_1234567-a63").id_number == "63-1234567-A63"
    # Any shape survives — normalise-only, nothing contentful is rejected.
    assert _employee(id_number="???").id_number == "???"


def test_names_are_case_normalised_never_rejected():
    assert _employee(first_name="mERCY").first_name == "Mercy"
    assert _employee(first_name="MERCY", last_name="mazarire").last_name == "Mazarire"
    assert _employee(first_name="McDonald").first_name == "McDonald"
    assert _employee(last_name="O'BRIEN").last_name == "O'Brien"


def test_phone_is_optional_and_blank_clears_to_none():
    assert _employee().phone is None
    assert _employee(phone="").phone is None
    assert _employee(phone="   ").phone is None


def test_phone_zw_mobile_collapses_to_canonical():
    assert _employee(phone="0778973142").phone == "+263 77 8973 142"
    assert _employee(phone="00263778973142").phone == "+263 77 8973 142"
    assert _employee(phone="+263778973142").phone == "+263 77 8973 142"
    assert _employee(phone="077 897 3142").phone == "+263 77 8973 142"


def test_phone_two_numbers_save_as_two_canonical_numbers():
    # The reported failure: two +263 numbers joined with " / " must save as two numbers.
    assert _employee(phone="+263 78 4130 394 / +263 71 6071 749").phone == \
        "+263 78 4130 394 / +263 71 6071 749"
    # Mixed local shapes canonicalise per number, joined the same way.
    assert _employee(phone="0778973142 / 0712345678").phone == \
        "+263 77 8973 142 / +263 71 2345 678"
    assert _employee(phone="0778973142, +263712345678").phone == \
        "+263 77 8973 142 / +263 71 2345 678"


def test_phone_one_malformed_number_rejects_the_whole_field():
    with pytest.raises(Exception):
        _employee(phone="+263 78 4130 394 / not-a-number")
    with pytest.raises(Exception):
        _employee(phone="0778973142 / 07123456789")


def test_phone_caps_are_enforced_never_truncated():
    # 9 ZW national digits max: a 10-digit 07… number is rejected, not cut.
    with pytest.raises(Exception):
        _employee(phone="07789731425")
    # E.164 max is 15 digits: 16 digits rejected.
    with pytest.raises(Exception):
        _employee(phone="+1234567890123456")
    # Malformed input is a 422-style field error, never stored silently.
    with pytest.raises(Exception):
        _employee(phone="not-a-number")
    # …while a valid 15-digit international passes untouched in shape.
    assert _employee(phone="+123456789012345").phone == "+123456789012345"


async def test_create_with_blank_employee_id_stores_null(patch_supabase):
    calls = patch_supabase([
        [{"id": 10, "employee_id": None, "date_of_engagement": "2020-01-01"}],
    ])
    result = await create_employee(_employee(employee_id=""), current_user={"user_id": "u1"})
    assert result["id"] == 10
    assert result["employee_id"] == ""
    # No clash-check select fired: straight to insert.
    assert [c["op"] for c in calls] == ["insert"]
    assert calls[0]["payload"]["employee_id"] is None


@pytest.mark.parametrize("stored_id", [None, ""])
async def test_update_without_a_mine_number_preserves_storage_value(patch_supabase, stored_id):
    existing = {"id": 5, "employee_id": stored_id, "first_name": "John", "last_name": "Doe",
                "designation": "Technician", "department": None, "section": None}
    calls = patch_supabase([[existing], [{**existing, "designation": "Fitter"}], [], [], []])

    result = await update_employee(5, _employee(employee_id="", designation="Fitter"),
                                   current_user={"user_id": "u1"})

    assert result["employee_id"] == ""
    assert result["designation"] == "Fitter"
    assert [c["op"] for c in calls] == ["select", "update", "update", "update", "update"]
    # The stored blank/NULL mine number is untouched by an unrelated edit...
    assert "employee_id" not in calls[1]["payload"]
    # ...while the designation copy follows this person's same-name blank rows
    # (owner, 19 Dec 2026), never keyed by the shared blank id alone.
    follows = calls[2:]
    assert {c["table"] for c in follows} == {"overtime", "leaves", "ppe_records"}
    for call in follows:
        assert call["payload"].get("position") == "Fitter"
        assert ("eq", "employee_name", "John Doe") in call["filters"]


async def test_update_clearing_an_issued_id_stores_null_and_repoints_history(patch_supabase):
    # Owner, 19 Dec 2026: a dummy mine number can be removed from the form. The
    # employee row stores NULL and each history table re-points by the OLD
    # number (leaves '' because its column is NOT NULL, overtime/PPE NULL).
    existing = {"id": 5, "employee_id": "C1165", "first_name": "John", "last_name": "Doe",
                "designation": "Technician", "department": None, "section": None}
    calls = patch_supabase([
        [existing],
        [{**existing, "employee_id": None}],
        [], [], [],
    ])
    result = await update_employee(5, _employee(employee_id=""), current_user={"user_id": "u1"})
    assert result["employee_id"] == ""

    emp_update = [c for c in calls if c["table"] == "employees" and c["op"] == "update"]
    assert len(emp_update) == 1
    assert emp_update[0]["payload"]["employee_id"] is None

    repoints = {c["table"]: c for c in calls if c["op"] == "update" and c["table"] != "employees"}
    assert set(repoints) == {"overtime", "leaves", "ppe_records"}
    assert repoints["overtime"]["payload"] == {"employee_id": None}
    assert repoints["ppe_records"]["payload"] == {"employee_id": None}
    assert repoints["leaves"]["payload"] == {"employee_id": ""}
    for call in repoints.values():
        assert ("eq", "employee_id", "C1165") in call["filters"]


async def test_update_issuing_an_id_to_a_blank_record_repoints_nothing(patch_supabase):
    calls = patch_supabase([
        [{"id": 5, "employee_id": "", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],
        [],  # clash check: no collision
        [{"id": 5, "employee_id": "C2000"}],
    ])
    result = await update_employee(5, _employee(employee_id="C2000"), current_user={"user_id": "u1"})
    assert result["employee_id"] == "C2000"
    # The '' key cannot be attributed to one person: no overtime/leaves/PPE
    # re-point fired, only the employees update itself.
    assert [c["table"] for c in calls if c["op"] == "update"] == ["employees"]


async def test_update_blank_to_blank_name_change_follows_same_name_blank_rows(patch_supabase):
    # A numberless person's copied name follows their same-name blank rows, so
    # a rename cannot strand their history under the old name (owner, 19 Dec
    # 2026). Rows of OTHER numberless people carry different names and stay put.
    calls = patch_supabase([
        [{"id": 5, "employee_id": "", "first_name": "John", "last_name": "Doe",
          "designation": "Technician", "department": None, "section": None}],
        [{"id": 5, "employee_id": ""}],
        [], [], [],
    ])
    await update_employee(5, _employee(employee_id="", first_name="Jonathan"), current_user={"user_id": "u1"})
    follows = [c for c in calls if c["table"] != "employees"]
    assert {c["table"] for c in follows} == {"overtime", "leaves", "ppe_records"}
    for call in follows:
        assert call["payload"].get("employee_name") == "Jonathan Doe"
        assert ("eq", "employee_name", "John Doe") in call["filters"]
        assert ("or_", "employee_id.is.null,employee_id.eq.") in call["filters"]


async def test_issuing_first_number_updates_linked_overtime_by_personnel_id(patch_supabase, monkeypatch):
    calls = patch_supabase([
        [{"id": 303, "employee_id": "", "first_name": "John", "last_name": "Doe", "designation": "Technician"}],
        [],
        [{"id": 303, "employee_id": "C303"}],
        [],
    ])
    monkeypatch.setattr(emp_mod, "has_columns", lambda *_: True)
    result = await update_employee(303, _employee(employee_id="C303"), current_user={"user_id": "u1"})

    assert result["employee_id"] == "C303"
    assert calls[-1]["table"] == "overtime"
    assert calls[-1]["op"] == "update"
    assert ("eq", "employee_db_id", 303) in calls[-1]["filters"]
    assert calls[-1]["payload"] == {"employee_id": "C303"}
