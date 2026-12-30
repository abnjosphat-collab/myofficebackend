# tests/test_leaves_crud.py — create_leave, get_leaves, get_leave, update_leave,
# delete_leave. Confirmed during this pass that leaves.py does NOT have the
# null-vs-unset PATCH bug (fixed project-wide once, reintroduced in 7 other files
# and fixed again in commit a4a3a87): update_leave already builds its payload with
# plain `updated.dict(exclude_unset=True)` and no redundant `is not None` filter on
# top, so an explicit `notes: null` correctly reaches the update payload — see
# test_update_leave_can_explicitly_clear_a_nullable_field below, a regression guard
# for that behavior rather than a fix.
#
# Uses the sanctioned "call the route coroutine directly against a fake supabase
# client" recipe (test_documents_folder_rename.py's generalized call-recording
# fake), since Query()/Depends() resolution is bypassed when calling directly.

import pytest
from pydantic import ValidationError
from fastapi import HTTPException

import app.routers.leaves as leaves_mod
from app.routers.leaves import (
    LeaveCreate, LeaveUpdate, BulkLeaveStatusUpdate,
    create_leave, get_leaves, get_leave, update_leave, delete_leave,
    bulk_update_leave_status,
)


# ─── Fake supabase — records every call for assertion ──────────────────────────────

class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, table_name, state, response_map):
        self.table_name = table_name
        self.state = state
        self._response_map = response_map
        self._filters = []
        self._order = None
        self._range = None
        self._payload = None
        self._op = "select"

    def select(self, *a, **k): return self
    def eq(self, col, val):
        self._filters.append((col, val))
        return self
    def in_(self, col, vals):
        self._filters.append((col, "in", vals))
        return self
    def lte(self, col, val):
        self._filters.append((col, "lte", val))
        return self
    def gte(self, col, val):
        self._filters.append((col, "gte", val))
        return self
    def limit(self, n):
        return self
    def order(self, col, desc=False):
        self._order = (col, desc)
        return self
    def range(self, start, end):
        self._range = (start, end)
        return self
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

    def execute(self):
        self.state.setdefault("calls", []).append(
            {"table": self.table_name, "op": self._op, "filters": list(self._filters), "payload": self._payload}
        )
        table_cfg = self._response_map.get(self.table_name, {})
        if self._op == "insert":
            return _Resp(table_cfg.get("insert_return", [{"id": 1, **(self._payload or {})}]))
        if self._op == "update":
            return _Resp(table_cfg.get("update_return", [{"id": 1, **(self._payload or {})}]))
        if self._op == "delete":
            return _Resp(table_cfg.get("delete_return", []))
        select_returns = table_cfg.get("select_returns")
        if select_returns is not None:
            idx = self.state.setdefault("select_call_idx", {}).get(self.table_name, 0)
            self.state["select_call_idx"][self.table_name] = idx + 1
            return _Resp(select_returns[min(idx, len(select_returns) - 1)])
        records = table_cfg.get("select_return", [])
        return _Resp(records[self._range[0]:self._range[1] + 1] if self._range else records)


class _FakeSupabase:
    def __init__(self, state, response_map):
        self.state = state
        self.response_map = response_map

    def table(self, name):
        return _FakeQuery(name, self.state, self.response_map)


@pytest.fixture
def patch_supabase(monkeypatch):
    def _patch(response_map: dict):
        state = {"calls": []}
        monkeypatch.setattr(leaves_mod, "supabase", _FakeSupabase(state, response_map))
        return state
    return _patch


def _leave_create_payload(**overrides):
    base = dict(
        employee_id="E1", employee_name="Jane Doe", position="Operator",
        contact_number="0770000000", leave_type="annual",
        start_date="2024-06-10", end_date="2024-06-12", reason="Family event",
    )
    base.update(overrides)
    return LeaveCreate(**base)


# ─── create_leave ────────────────────────────────────────────────────────────────

async def test_create_leave_computes_total_days_and_defaults_pending_status(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 1, "employee_id": "E1", "status": "pending", "total_days": 3}]},
        "employees": {"select_return": [{"id": 42}]},
    })
    result = await create_leave(_leave_create_payload(), current_user={"user_id": "u1"})
    assert result["status"] == "pending"

    inserts = [c for c in state["calls"] if c["op"] == "insert"]
    assert len(inserts) == 1
    payload = inserts[0]["payload"]
    assert payload["total_days"] == 3  # 10th-12th inclusive
    assert payload["status"] == "pending"
    assert payload["start_date"] == "2024-06-10"


async def test_create_leave_raises_500_when_insert_returns_nothing(patch_supabase):
    patch_supabase({"leaves": {"insert_return": []}, "employees": {"select_return": [{"id": 42}]}})
    with pytest.raises(HTTPException) as exc_info:
        await create_leave(_leave_create_payload(), current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 500


async def test_create_leave_refuses_a_number_not_on_the_register(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 1}]},
        "employees": {"select_return": []},
    })
    with pytest.raises(HTTPException) as exc_info:
        await create_leave(_leave_create_payload(), current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 422
    assert [c for c in state["calls"] if c["op"] == "insert"] == []


async def test_create_leave_refuses_a_blank_number(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 1}]},
        "employees": {"select_return": [{"id": 42}]},
    })
    with pytest.raises(HTTPException) as exc_info:
        await create_leave(_leave_create_payload(employee_id="  "), current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 422
    assert [c for c in state["calls"] if c["op"] == "insert"] == []


def test_leave_create_rejects_end_date_before_start_date():
    with pytest.raises(ValidationError, match="End date must be after start date"):
        _leave_create_payload(start_date="2024-06-12", end_date="2024-06-10")


# ─── get_leaves ──────────────────────────────────────────────────────────────────

async def test_get_leaves_no_filters_returns_all(patch_supabase):
    records = [{"id": 1, "status": "pending"}, {"id": 2, "status": "approved"}]
    state = patch_supabase({"leaves": {"select_return": records}})
    result = await get_leaves(status=None, leave_type=None, overtime_id=None)
    assert result == records
    call = state["calls"][0]
    assert call["filters"] == []


async def test_get_leaves_filters_by_status_and_leave_type(patch_supabase):
    state = patch_supabase({"leaves": {"select_return": [{"id": 1}]}})
    await get_leaves(status="approved", leave_type="sick", overtime_id=None)
    call = state["calls"][0]
    assert ("status", "approved") in call["filters"]
    assert ("leave_type", "sick") in call["filters"]


async def test_get_leaves_narrows_to_one_person(patch_supabase):
    # The Personnel detail reads one person's leave this way.
    state = patch_supabase({"leaves": {"select_return": [{"id": 1}]}})
    await get_leaves(status=None, leave_type=None, overtime_id=None, employee_id="C0106")
    assert ("employee_id", "C0106") in state["calls"][0]["filters"]


async def test_get_leaves_reads_beyond_first_database_page(patch_supabase):
    records = [{"id": i, "status": "approved"} for i in range(1001)]
    state = patch_supabase({"leaves": {"select_return": records}})
    result = await get_leaves(status="approved", leave_type=None, overtime_id=None)
    assert len(result) == 1001
    assert len(state["calls"]) == 2


async def test_get_leaves_raises_500_on_db_failure(monkeypatch):
    class _RaisingQuery:
        def select(self, *a, **k): return self
        def eq(self, *a, **k): return self
        def order(self, *a, **k): return self
        def range(self, *a, **k): return self
        def execute(self): raise Exception("db unreachable")

    class _RaisingSupabase:
        def table(self, name): return _RaisingQuery()

    monkeypatch.setattr(leaves_mod, "supabase", _RaisingSupabase())
    with pytest.raises(HTTPException) as exc_info:
        await get_leaves(status=None, leave_type=None, overtime_id=None)
    assert exc_info.value.status_code == 500


# ─── get_leave ───────────────────────────────────────────────────────────────────

async def test_get_leave_returns_row_when_found(patch_supabase):
    patch_supabase({"leaves": {"select_return": [{"id": 5, "employee_name": "Jane"}]}})
    result = await get_leave(5)
    assert result["employee_name"] == "Jane"


async def test_get_leave_404_when_missing(patch_supabase):
    patch_supabase({"leaves": {"select_return": []}})
    with pytest.raises(HTTPException) as exc_info:
        await get_leave(999)
    assert exc_info.value.status_code == 404


# ─── update_leave ────────────────────────────────────────────────────────────────

def test_leave_update_rejects_end_date_before_start_date():
    with pytest.raises(ValidationError, match="End date must be after start date"):
        LeaveUpdate(start_date="2024-06-12", end_date="2024-06-10")


async def test_update_leave_converts_start_date_only_update_to_isoformat(patch_supabase):
    # Sending only start_date (no end_date) exercises the start_date-specific
    # isoformat-conversion branch independently of the end_date one.
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12"}
    state = patch_supabase({
        "leaves": {
            "select_return": [existing],
            "update_return": [{**existing, "start_date": "2024-06-08", "total_days": 5}],
        },
    })
    await update_leave(1, LeaveUpdate(start_date="2024-06-08"), authorization=None, current_user={"user_id": "u1"})
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert update_calls[0]["payload"]["start_date"] == "2024-06-08"
    assert isinstance(update_calls[0]["payload"]["start_date"], str)


async def test_update_leave_falls_back_to_fetch_when_update_returns_no_row(patch_supabase):
    # Some Supabase configurations return no row from .update() even on success
    # (e.g. RLS without a SELECT policy on the updated row) — the handler must
    # fall back to a fresh SELECT rather than treating that as a failure.
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12", "notes": "old"}
    state = patch_supabase({
        "leaves": {
            "select_returns": [[existing], [{**existing, "notes": "new"}]],
            "update_return": [],
        },
    })
    result = await update_leave(1, LeaveUpdate(notes="new"), authorization=None, current_user={"user_id": "u1"})
    assert result["notes"] == "new"


async def test_update_leave_500_when_update_and_fallback_fetch_both_return_nothing(patch_supabase):
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12"}
    patch_supabase({
        # 1st select: the decided-status check; 2nd: get_or_404 (the record exists); 3rd: the fallback fetch (nothing)
        "leaves": {"select_returns": [[existing], [existing], []], "update_return": []},
    })
    with pytest.raises(HTTPException) as exc_info:
        await update_leave(1, LeaveUpdate(notes="new"), authorization=None, current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 500


async def test_update_leave_recomputes_total_days_when_dates_change(patch_supabase):
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12"}
    state = patch_supabase({
        "leaves": {
            "select_return": [existing],
            "update_return": [{**existing, "end_date": "2024-06-15", "total_days": 6}],
        },
    })
    result = await update_leave(
        1, LeaveUpdate(end_date="2024-06-15"), authorization=None, current_user={"user_id": "u1"},
    )
    assert result["total_days"] == 6
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert update_calls[0]["payload"]["total_days"] == 6
    assert update_calls[0]["payload"]["end_date"] == "2024-06-15"


async def test_update_leave_no_fields_sent_returns_existing_without_update_call(patch_supabase):
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12", "notes": "orig"}
    state = patch_supabase({"leaves": {"select_return": [existing]}})
    result = await update_leave(1, LeaveUpdate(), authorization=None, current_user={"user_id": "u1"})
    assert result == existing
    assert [c for c in state["calls"] if c["op"] == "update"] == []


async def test_update_leave_can_explicitly_clear_a_nullable_field(patch_supabase):
    # Regression guard: exclude_unset=True with no redundant `is not None` filter
    # means an explicit null must reach the update payload, not be silently dropped.
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12", "emergency_contact": "0821234567"}
    state = patch_supabase({
        "leaves": {"select_return": [existing], "update_return": [{**existing, "emergency_contact": None}]},
    })
    result = await update_leave(
        1, LeaveUpdate(emergency_contact=None), authorization=None, current_user={"user_id": "u1"},
    )
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert len(update_calls) == 1
    assert update_calls[0]["payload"]["emergency_contact"] is None
    assert result["emergency_contact"] is None


async def test_update_leave_404_when_missing(patch_supabase):
    patch_supabase({"leaves": {"select_return": []}})
    with pytest.raises(HTTPException) as exc_info:
        await update_leave(999, LeaveUpdate(notes="x"), authorization=None, current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 404


async def test_update_leave_approving_without_manager_role_is_rejected(patch_supabase, monkeypatch):
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12"}
    state = patch_supabase({"leaves": {"select_return": [existing]}})

    async def _fake_gate(status, trigger_statuses, min_role, authorization, context="Status change"):
        if status in trigger_statuses:
            raise HTTPException(status_code=403, detail="Permission denied.")
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _fake_gate)

    with pytest.raises(HTTPException) as exc_info:
        await update_leave(1, LeaveUpdate(status="approved"), authorization=None, current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 403
    # No DB mutation should have happened once the role gate rejected the request.
    assert [c for c in state["calls"] if c["op"] == "update"] == []


async def test_editing_a_decided_leave_needs_a_manager(patch_supabase, monkeypatch):
    for decided in ("approved", "rejected"):
        existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12", "status": decided}
        state = patch_supabase({"leaves": {"select_return": [existing]}})

        def _refuse(min_role):
            async def _check(authorization=None):
                raise HTTPException(status_code=403, detail=f"Permission denied. Requires {min_role}+ role.")
            return _check
        monkeypatch.setattr(leaves_mod, "require_role", _refuse)
        for change in (LeaveUpdate(notes="changed"), LeaveUpdate(status="pending")):
            with pytest.raises(HTTPException) as exc_info:
                await update_leave(1, change, authorization=None, current_user={"user_id": "u1"})
            assert exc_info.value.status_code == 403  # a 403, not wrapped into a 500
        assert [c for c in state["calls"] if c["op"] == "update"] == []


async def test_editing_a_pending_leave_needs_no_special_role(patch_supabase, monkeypatch):
    existing = {"id": 1, "start_date": "2024-06-10", "end_date": "2024-06-12", "status": "pending", "notes": ""}
    patch_supabase({"leaves": {"select_return": [existing], "update_return": [{**existing, "notes": "x"}]}})

    def _must_not_be_asked(min_role):
        raise AssertionError("a pending leave edit must not need a manager")
    monkeypatch.setattr(leaves_mod, "require_role", _must_not_be_asked)
    result = await update_leave(1, LeaveUpdate(notes="x"), authorization=None, current_user={"user_id": "u1"})
    assert result["notes"] == "x"


def test_deleting_a_leave_requires_a_manager():
    import inspect
    default = inspect.signature(leaves_mod.delete_leave).parameters["current_user"].default
    assert default.dependency.__name__ == "_check"  # the require_role('manager') dependency, not plain sign-in


# ─── bulk_update_leave_status ────────────────────────────────────────────────────

def _leave_row(**overrides):
    base = dict(
        id=1, employee_id="E1", employee_name="Jane", position="Op", contact_number="077",
        leave_type="annual", start_date="2024-06-10", end_date="2024-06-12", total_days=3,
        reason="Trip", status="pending", applied_date="2024-06-01T10:00:00",
    )
    base.update(overrides)
    return base


async def test_bulk_update_leave_status_approve_happy_path(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)
    monkeypatch.setattr(leaves_mod, "resolve_designation", lambda *a, **k: "Winder Technician")

    state = patch_supabase({
        "leaves": {
            "select_return": [_leave_row(id=1), _leave_row(id=2)],
            "update_return": [
                _leave_row(id=1, status="approved"),
                _leave_row(id=2, status="approved"),
            ],
        },
    })
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[1, 2, 3], status="approved"),
        authorization=None,
        current_user={"user_id": "u1", "name": "Wendy Winder"},
    )
    assert result.succeeded == 2
    assert result.failed == 1
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert len(update_calls) == 1
    # Level 1 signature only; the leave stays pending until level 3.
    assert update_calls[0]["payload"]["status"] == "pending"
    assert update_calls[0]["payload"]["sig_level_1_by"] == "Wendy Winder"
    assert ("id", "in", [1, 2]) in update_calls[0]["filters"]
    assert ("status", "in", ["pending", "rejected"]) in update_calls[0]["filters"]


async def test_bulk_approve_engineering_manager_is_skipped_at_level_2(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)
    monkeypatch.setattr(leaves_mod, "resolve_designation", lambda *a, **k: "Engineering Manager")
    lvl1 = {**_leave_row(id=1), "sig_level_1_by": "Foreman One"}
    state = patch_supabase({"leaves": {"select_return": [lvl1], "update_return": [lvl1]}})
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[1], status="approved"),
        authorization=None,
        current_user={"user_id": "u1", "name": "Edson Mavhondo"},
    )
    assert result.succeeded == 0 and result.failed == 1
    assert [c for c in state["calls"] if c["op"] == "update"] == []


async def test_bulk_approve_foreman_signs_level_2_as_stand_in(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)
    monkeypatch.setattr(leaves_mod, "resolve_designation", lambda *a, **k: "Foreman")
    lvl1 = {**_leave_row(id=1), "sig_level_1_by": "Winder Tech"}
    state = patch_supabase({"leaves": {"select_return": [lvl1], "update_return": [lvl1]}})
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[1], status="approved"),
        authorization=None,
        current_user={"user_id": "u1", "name": "Fred Foreman"},
    )
    assert result.succeeded == 1 and result.failed == 0
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert update_calls[0]["payload"]["sig_level_2_by"] == "Fred Foreman"
    assert update_calls[0]["payload"]["status"] == "pending"


async def test_bulk_approve_signs_a_rejected_leave_again(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)
    monkeypatch.setattr(leaves_mod, "resolve_designation", lambda *a, **k: "Winder Technician")
    monkeypatch.setattr(leaves_mod, "overlapping_leave", lambda *a, **k: None)

    state = patch_supabase({
        "leaves": {
            "select_return": [_leave_row(id=1), _leave_row(id=2, status="rejected")],
            "update_return": [
                _leave_row(id=1, status="approved"),
                _leave_row(id=2, status="approved"),
            ],
        },
    })
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[1, 2], status="approved"),
        authorization=None,
        current_user={"user_id": "u1"},
    )
    assert result.succeeded == 2
    assert result.failed == 0
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert ("id", "in", [1, 2]) in update_calls[0]["filters"]


async def test_bulk_approve_skips_a_rejected_leave_that_would_clash(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)
    monkeypatch.setattr(leaves_mod, "overlapping_leave", lambda *a, **k: {"id": 99})

    state = patch_supabase({
        "leaves": {
            "select_return": [_leave_row(id=2, status="rejected")],
            "update_return": [_leave_row(id=2, status="approved")],
        },
    })
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[2], status="approved"),
        authorization=None,
        current_user={"user_id": "u1"},
    )
    assert result.succeeded == 0
    assert result.failed == 1
    assert [c for c in state["calls"] if c["op"] == "update"] == []


async def test_bulk_reject_stays_pending_only(patch_supabase, monkeypatch):
    async def _allow_gate(*a, **k):
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _allow_gate)

    state = patch_supabase({
        "leaves": {
            "select_return": [_leave_row(id=1), _leave_row(id=2, status="rejected")],
            "update_return": [_leave_row(id=1, status="rejected")],
        },
    })
    result = await bulk_update_leave_status(
        BulkLeaveStatusUpdate(ids=[1, 2], status="rejected"),
        authorization=None,
        current_user={"user_id": "u1"},
    )
    assert result.succeeded == 1
    assert result.failed == 1
    update_calls = [c for c in state["calls"] if c["op"] == "update"]
    assert ("id", "in", [1]) in update_calls[0]["filters"]
    assert ("status", "pending") in update_calls[0]["filters"]


async def test_bulk_update_leave_status_without_manager_is_403(patch_supabase, monkeypatch):
    patch_supabase({"leaves": {"update_return": []}})

    async def _fake_gate(status, trigger_statuses, min_role, authorization, context="Status change"):
        if status in trigger_statuses:
            raise HTTPException(status_code=403, detail="Permission denied.")
        return None
    monkeypatch.setattr(leaves_mod, "require_role_if_status_in", _fake_gate)

    with pytest.raises(HTTPException) as exc_info:
        await bulk_update_leave_status(
            BulkLeaveStatusUpdate(ids=[5], status="rejected"),
            authorization=None,
            current_user={"user_id": "u1"},
        )
    assert exc_info.value.status_code == 403


# ─── delete_leave ────────────────────────────────────────────────────────────────

async def test_delete_leave_success(patch_supabase):
    state = patch_supabase({"leaves": {"select_return": [{"id": 1}]}})
    result = await delete_leave(1, current_user={"user_id": "u1"})
    assert result == {"success": True, "detail": "Leave 1 deleted"}
    assert any(c["op"] == "delete" for c in state["calls"])


async def test_delete_leave_404_when_missing(patch_supabase):
    patch_supabase({"leaves": {"select_return": []}})
    with pytest.raises(HTTPException) as exc_info:
        await delete_leave(999, current_user={"user_id": "u1"})
    assert exc_info.value.status_code == 404

# --- overtime_id link (take-as-leave) ---

async def test_create_leave_carries_the_overtime_link_when_sent(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 9, "overtime_id": 7, "status": "approved"}]},
        "employees": {"select_return": [{"id": 42}]},
    })
    result = await create_leave(_leave_create_payload(overtime_id=7), current_user={"user_id": "u1"})
    assert result["overtime_id"] == 7
    inserts = [c for c in state["calls"] if c["op"] == "insert"]
    assert inserts[0]["payload"]["overtime_id"] == 7


async def test_create_leave_without_mine_number_records_against_register_link(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 10, "status": "pending"}]},
        "employees": {"select_return": [{"id": 42}]},
    })
    await create_leave(_leave_create_payload(employee_id="", employee_db_id=42), current_user={"user_id": "u1"})
    inserts = [c for c in state["calls"] if c["op"] == "insert"]
    assert inserts[0]["payload"]["employee_id"] == ""
    assert inserts[0]["payload"]["employee_db_id"] == 42


async def test_create_leave_omits_the_link_when_not_sent(patch_supabase):
    state = patch_supabase({
        "leaves": {"insert_return": [{"id": 9, "status": "pending"}]},
        "employees": {"select_return": [{"id": 42}]},
    })
    await create_leave(_leave_create_payload(), current_user={"user_id": "u1"})
    inserts = [c for c in state["calls"] if c["op"] == "insert"]
    assert "overtime_id" not in inserts[0]["payload"]


async def test_get_leaves_filters_by_overtime_id(patch_supabase):
    state = patch_supabase({"leaves": {"select_return": [{"id": 9}]}})
    await get_leaves(status=None, leave_type=None, overtime_id=7)
    assert ("overtime_id", 7) in state["calls"][0]["filters"]


# ─── employee_on_register: blank mine number + stable register link (owner, 30 Dec 2026) ───

class _RegisterQuery:
    def __init__(self, rows):
        self._rows = rows
        self._filters = {}
        self._limit = None

    def select(self, *a, **k):
        return self

    def eq(self, column, value):
        self._filters[column] = value
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        rows = [r for r in self._rows if all(r.get(k) == v for k, v in self._filters.items())]
        return type("R", (), {"data": rows[: self._limit]})()


class _RegisterDb:
    def __init__(self, rows):
        self._rows = rows

    def table(self, _name):
        return _RegisterQuery(self._rows)


def test_employee_on_register_by_proper_number():
    from app.scope import employee_on_register
    db = _RegisterDb([{"id": 42, "employee_id": "E42"}])
    assert employee_on_register(db, "E42", None) is True
    assert employee_on_register(db, "NOPE", None) is False
    assert employee_on_register(db, "", None) is False


def test_employee_on_register_by_link_when_number_not_issued_yet():
    from app.scope import employee_on_register
    assert employee_on_register(_RegisterDb([{"id": 42, "employee_id": ""}]), "", 42) is True
    assert employee_on_register(_RegisterDb([{"id": 42, "employee_id": "..."}]), "...", 42) is True
    assert employee_on_register(_RegisterDb([{"id": 42, "employee_id": ""}]), "", 99) is False
    # A register id never validates a different proper number than the row carries.
    assert employee_on_register(_RegisterDb([{"id": 42, "employee_id": "E42"}]), "OTHER", 42) is False