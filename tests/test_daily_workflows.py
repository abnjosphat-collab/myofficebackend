# tests/test_daily_workflows.py — completion-of-works register and visitor
# gate passes: server references, state machine, preserved issued records.
import pytest
from fastapi import HTTPException

import app.routers.completion_works as cow_mod
import app.routers.visitor_passes as vp_mod
from app.routers.completion_works import CompletionWorkCreate, CompletionWorkUpdate, create_completion_work, update_completion_work
from app.routers.visitor_passes import VisitorPassCreate, VisitorPassUpdate, create_visitor_pass, update_visitor_pass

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
    def like(self, *_a, **_k): return self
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
    fake_db = _FakeSupabase(state)
    monkeypatch.setattr(cow_mod, "supabase", fake_db)
    monkeypatch.setattr(vp_mod, "supabase", fake_db)
    return state


async def test_completion_create_generates_reference(fake):
    fake["responses"] = {"completion_works": [[], [{"id": 1, "reference": "COW-2026-0001"}]]}
    out = await create_completion_work(CompletionWorkCreate(title="Winder rope change"), current_user=USER)
    assert out["reference"].startswith("COW-")
    insert = [c for c in fake["calls"] if c["op"] == "insert"][0]["payload"]
    assert insert["status"] == "prepared"


async def test_completion_with_signatory_needs_a_name(fake):
    existing = {"id": 1, "reference": "COW-2026-0001", "title": "Winder", "status": "prepared", "signatory_name": "", "signed_copy_ref": "", "updated_at": "2026-12-01T00:00:00"}
    fake["responses"] = {"completion_works": [[existing]]}
    with pytest.raises(HTTPException) as exc:
        await update_completion_work(1, CompletionWorkUpdate(status="with_signatory"), current_user=USER)
    assert exc.value.status_code == 422


async def test_completion_filed_record_is_preserved(fake):
    existing = {"id": 1, "reference": "COW-2026-0001", "title": "Winder", "status": "signed_filed", "signatory_name": "Ann", "signed_copy_ref": "COW scan.pdf", "updated_at": "2026-12-01T00:00:00"}
    fake["responses"] = {"completion_works": [[existing]]}
    with pytest.raises(HTTPException) as exc:
        await update_completion_work(1, CompletionWorkUpdate(title="Changed"), current_user=USER)
    assert exc.value.status_code == 409


async def test_visitor_create_stamps_host_and_reference(fake):
    fake["responses"] = {
        "visitor_passes": [[], [{"id": 1, "pass_ref": "VP-2026-0001"}]],
        "employees": [[PERSON]],
    }
    out = await create_visitor_pass(
        VisitorPassCreate(visitor_name="John Visitor", visitor_company="Supplier Ltd", host_employee_db_id=7, purpose="Delivery", visit_date="2026-12-28"),
        current_user=USER,
    )
    assert out["pass_ref"].startswith("VP-")
    insert = [c for c in fake["calls"] if c["table"] == "visitor_passes" and c["op"] == "insert"][0]["payload"]
    assert insert["host_name"] == "Ann Alpha"
    assert insert["status"] == "draft"


async def test_visitor_issued_identity_is_frozen(fake):
    existing = {"id": 1, "pass_ref": "VP-2026-0001", "visitor_name": "John Visitor", "host_employee_db_id": 7,
                "host_employee_id": "E7", "visit_date": "2026-12-28", "time_in": "08:00", "status": "issued",
                "signed_copy_ref": "", "updated_at": "2026-12-01T00:00:00"}
    fake["responses"] = {"visitor_passes": [[existing]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(visitor_name="Someone Else"), current_user=USER)
    assert exc.value.status_code == 409


async def test_visitor_signed_filing_needs_copy_ref(fake):
    existing = {"id": 1, "pass_ref": "VP-2026-0001", "visitor_name": "John Visitor", "status": "issued",
                "signed_copy_ref": "", "updated_at": "2026-12-01T00:00:00"}
    fake["responses"] = {"visitor_passes": [[existing]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(status="signed_filed"), current_user=USER)
    assert exc.value.status_code == 422


def _pass(status):
    return {"id": 1, "pass_ref": "VP-2026-0001", "visitor_name": "John Visitor", "host_employee_db_id": 7,
            "visit_date": "2026-12-28", "time_in": "08:00", "status": status,
            "signed_copy_ref": "VP-2026-0001 signed.pdf", "updated_at": "2026-12-01T00:00:00"}


async def test_visitor_lifecycle_only_moves_forward(fake):
    # draft -> signed_filed directly, and issued -> closed skipping the filing, are both refused.
    fake["responses"] = {"visitor_passes": [[_pass("draft")]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(status="signed_filed", signed_copy_ref="x.pdf"), current_user=USER)
    assert exc.value.status_code == 409
    fake["responses"] = {"visitor_passes": [[_pass("issued")]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(status="closed"), current_user=USER)
    assert exc.value.status_code == 409


async def test_visitor_signed_pass_can_be_closed_but_not_edited(fake):
    fake["responses"] = {"visitor_passes": [[_pass("signed_filed")], [], [{"id": 1, "status": "closed"}]]}
    out = await update_visitor_pass(1, VisitorPassUpdate(status="closed"), current_user=USER)
    assert out["status"] == "closed"
    fake["responses"] = {"visitor_passes": [[_pass("signed_filed")]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(purpose="Changed"), current_user=USER)
    assert exc.value.status_code == 409
    fake["responses"] = {"visitor_passes": [[_pass("closed")]]}
    with pytest.raises(HTTPException) as exc:
        await update_visitor_pass(1, VisitorPassUpdate(purpose="Changed"), current_user=USER)
    assert exc.value.status_code == 409


async def test_visitor_create_keeps_time_out(fake):
    fake["responses"] = {
        "visitor_passes": [[], [{"id": 1, "pass_ref": "VP-2026-0001"}]],
        "employees": [[PERSON]],
    }
    await create_visitor_pass(
        VisitorPassCreate(visitor_name="John Visitor", host_employee_db_id=7, visit_date="2026-12-28", time_in="08:00", time_out="16:30"),
        current_user=USER,
    )
    insert = [c for c in fake["calls"] if c["table"] == "visitor_passes" and c["op"] == "insert"][0]["payload"]
    assert insert["time_out"] == "16:30"
