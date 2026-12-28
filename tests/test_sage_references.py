# tests/test_sage_references.py — Sage reference companion records behind the
# Requisitions router: server-stamped requester, global duplicate refusal,
# signed marker, correction with optimistic concurrency.
import pytest
from fastapi import HTTPException

import app.routers.requisitions as req_mod
from app.routers.requisitions import (
    SageReferenceCreate, SageReferenceUpdate,
    check_sage_reference, create_sage_reference, get_sage_references,
    update_sage_reference,
)

USER = {"user_id": "u-1", "email": "clerk@x.com", "name": "Clerk", "role": "user"}
PERSON = {"id": 7, "employee_id": "E7", "first_name": "Ann", "last_name": "Alpha", "section": "Electrical", "department": "Engineering"}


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
    def neq(self, *_a, **_k): return self
    def ilike(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a, **_k): return self

    def insert(self, data): self._op = "insert"; self._payload = data; return self
    def update(self, data): self._op = "update"; self._payload = data; return self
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
    monkeypatch.setattr(req_mod, "supabase", _FakeSupabase(state))
    return state


async def test_create_stamps_requester_from_register(fake):
    fake["responses"] = {
        "requisition_sage_references": [[], [{"id": 1, "sage_number": "SG-001"}]],
        "employees": [[PERSON]],
    }
    out = await create_sage_reference(
        SageReferenceCreate(requester_employee_db_id=7, items_text="Cable glands", sage_number=" SG-001 "),
        current_user=USER,
    )
    assert out["id"] == 1
    insert = [c for c in fake["calls"] if c["op"] == "insert"][0]["payload"]
    assert insert["requester_name"] == "Ann Alpha"
    assert insert["requester_employee_id"] == "E7"
    assert insert["sage_number"] == "SG-001"
    assert insert["signed"] is False
    assert insert["created_by"] == "Clerk"


async def test_create_refuses_duplicate_case_insensitive(fake):
    fake["responses"] = {
        "requisition_sage_references": [[{"id": 3, "sage_number": "sg-001", "requester_name": "Bob Beta"}]],
    }
    with pytest.raises(HTTPException) as exc:
        await create_sage_reference(
            SageReferenceCreate(requester_employee_db_id=7, items_text="Bolts", sage_number="SG-001"),
            current_user=USER,
        )
    assert exc.value.status_code == 409
    assert not [c for c in fake["calls"] if c["op"] == "insert"]


async def test_create_refuses_unknown_requester(fake):
    fake["responses"] = {
        "requisition_sage_references": [[]],
        "employees": [[]],
    }
    with pytest.raises(HTTPException) as exc:
        await create_sage_reference(
            SageReferenceCreate(requester_employee_db_id=999, items_text="Bolts", sage_number="SG-9"),
            current_user=USER,
        )
    assert exc.value.status_code == 422


async def test_check_reports_existing_match(fake):
    fake["responses"] = {"requisition_sage_references": [[{"id": 5, "sage_number": "SG-5", "requester_name": "Ann Alpha"}]]}
    out = await check_sage_reference("sg-5", current_user=USER)
    assert out == {"exists": True, "id": 5, "sage_number": "SG-5", "requester_name": "Ann Alpha"}


async def test_list_search_matches_items_and_number(fake):
    fake["responses"] = {"requisition_sage_references": [[
        {"id": 1, "requester_name": "Ann Alpha", "requester_employee_id": "E7", "sage_number": "SG-1", "items_text": "Cable glands", "signed": False},
        {"id": 2, "requester_name": "Bob Beta", "requester_employee_id": "E8", "sage_number": "SG-2", "items_text": "Bolts", "signed": True},
    ]]}
    out = await get_sage_references(search="glands", current_user=USER)
    assert [r["id"] for r in out] == [1]


async def test_update_signed_marker_and_stale_refusal(fake):
    existing = {"id": 1, "sage_number": "SG-1", "items_text": "Bolts", "signed": False,
                "requester_employee_db_id": 7, "updated_at": "2026-12-01T00:00:00"}
    fake["responses"] = {"requisition_sage_references": [[existing], [existing], [{**existing, "signed": True}]]}
    out = await update_sage_reference(1, SageReferenceUpdate(signed=True, expected_updated_at="2026-12-01T00:00:00"), current_user=USER)
    assert out["signed"] is True

    fake["responses"] = {"requisition_sage_references": [[existing]]}
    fake["calls"] = []
    with pytest.raises(HTTPException) as exc:
        await update_sage_reference(1, SageReferenceUpdate(signed=True, expected_updated_at="2026-11-01T00:00:00"), current_user=USER)
    assert exc.value.status_code == 409
