# tests/test_staff_requisitions.py — staff requisition register: draft capture
# with unknowns allowed, server validation, issue gate, immutable paper
# sign-off record, locked G.M. decision, version-guarded saves, scope.
from datetime import date

import pytest
from fastapi import HTTPException

import app.routers.staff_requisitions as sr
from app.routers.staff_requisitions import (
    BudgetLine, RequestedLine, StaffRequisitionCreate, StaffRequisitionUpdate,
    create_staff_requisition, delete_staff_requisition, get_staff_requisition,
    update_staff_requisition,
)

USER = {"user_id": "u-1", "email": "clerk@x.com", "name": "Clerk", "role": "manager"}
SCOPED_MINING = {"user_id": "u-2", "email": "m@x.com", "name": "Miner", "role": "clerk",
                 "scope": {"kind": "department", "value": "Mining"}}


class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _FakeQuery:
    def __init__(self, table_name, state):
        self.table_name = table_name
        self.state = state
        self._op = "select"
        self._payload = None

    def select(self, *_a, **_k): self._op = "select"; return self
    def eq(self, *_a, **_k): return self
    def neq(self, *_a, **_k): return self
    def gte(self, *_a, **_k): return self
    def lte(self, *_a, **_k): return self
    def ilike(self, *_a, **_k): return self
    def like(self, *_a, **_k): return self
    def is_(self, *_a, **_k): return self
    def in_(self, *_a, **_k): return self
    def or_(self, *_a, **_k): return self
    def order(self, *_a, **_k): return self
    def range(self, *_a, **_k): return self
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
    monkeypatch.setattr(sr, "supabase", _FakeSupabase(state))
    return state


def header(**over):
    row = {"id": 1, "staff_ref": "SRF-2026-0001", "request_date": "2026-12-20",
           "department": "Electrical", "cost_centre": "", "justification": "Replace the leaver.",
           "status": "draft", "gm_decision": None, "version": 1,
           "hos_name": "", "hos_signed_date": None, "hos_evidence_ref": "", "hos_evidence_document_id": None,
           "hod_name": "", "hod_signed_date": None, "hod_evidence_ref": "", "hod_evidence_document_id": None,
           "hrm_name": "", "hrm_signed_date": None, "hrm_evidence_ref": "", "hrm_evidence_document_id": None,
           "gm_name": "", "gm_signed_date": None, "gm_evidence_ref": "", "gm_evidence_document_id": None,
           "updated_at": "2026-12-20T08:00:00"}
    row.update(over)
    return row


def full_body(**over):
    body = {
        "request_date": "2026-12-20", "department": "Electrical",
        "justification": "Replace the leaver.",
        "budget_lines": [{"position": "Fitter", "budgeted": 6, "employed": 5, "vacancies": 1}],
        "requested_lines": [{"position": "Fitter", "people_count": 1, "job_grade": "C1",
                             "start_date": "2027-01-05", "end_date": None,
                             "on_approved_budget": True, "kind": "NR"}],
    }
    body.update(over)
    return StaffRequisitionCreate(**body)


async def test_create_draft_keeps_lines_and_unknowns(fake):
    fake["responses"] = {
        "staff_requisitions": [[{"staff_ref": "SRF-2026-0007"}], [header()]],
        "staff_requisition_budget_lines": [[]],
        "staff_requisition_requested_lines": [[]],
    }
    # _next_ref reads the top existing ref; then insert, then line reads for detail.
    fake["responses"]["staff_requisition_budget_lines"] = [[], []]
    fake["responses"]["staff_requisition_requested_lines"] = [[], []]
    # Line inserts also execute against those tables.
    fake["responses"]["staff_requisition_budget_lines"] = [[], [], []]
    fake["responses"]["staff_requisition_requested_lines"] = [[], [], []]
    out = await create_staff_requisition(full_body(
        budget_lines=[{"position": "Fitter", "budgeted": 6, "employed": None, "vacancies": None}],
    ), current_user=USER)
    insert = [c for c in fake["calls"] if c["table"] == "staff_requisitions" and c["op"] == "insert"][0]["payload"]
    assert insert["staff_ref"] == f"SRF-{date.today().year}-0008"  # ref year follows the run date
    budget_insert = [c for c in fake["calls"] if c["table"] == "staff_requisition_budget_lines" and c["op"] == "insert"][0]["payload"]
    assert budget_insert[0]["employed"] is None  # missing stays missing, never invented as zero
    assert budget_insert[0]["vacancies"] is None
    assert out["id"] == 1


async def test_create_refuses_negative_counts_and_backwards_dates(fake):
    with pytest.raises(HTTPException) as exc:
        await create_staff_requisition(full_body(
            budget_lines=[BudgetLine(position="Fitter", budgeted=-1)],
        ), current_user=USER)
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        await create_staff_requisition(full_body(
            requested_lines=[RequestedLine(position="Fitter", people_count=1, start_date="2027-02-01", end_date="2027-01-01")],
        ), current_user=USER)
    assert exc.value.status_code == 422


async def test_issue_requires_complete_form(fake):
    fake["responses"] = {
        "staff_requisitions": [[header(justification="")]],
        "staff_requisition_budget_lines": [[]],
        "staff_requisition_requested_lines": [[{"position": "Fitter", "people_count": 1}]],
    }
    with pytest.raises(HTTPException) as exc:
        await update_staff_requisition(1, StaffRequisitionUpdate(status="issued"), current_user=USER)
    assert exc.value.status_code == 422 and "justification" in exc.value.detail


async def test_recorded_signature_cannot_be_changed(fake):
    existing = header(hos_name="Ann Chefe", hos_signed_date="2026-12-21", hos_evidence_ref="scan.pdf")
    fake["responses"] = {"staff_requisitions": [[existing]]}
    with pytest.raises(HTTPException) as exc:
        await update_staff_requisition(1, StaffRequisitionUpdate(
            signatures={"hos": {"name": "Someone Else", "signed_date": "2026-12-21", "evidence_ref": "scan.pdf"}},
        ), current_user=USER)
    assert exc.value.status_code == 409


async def test_gm_decision_locks_once_recorded(fake):
    fake["responses"] = {"staff_requisitions": [[header(gm_decision="authorised")]]}
    with pytest.raises(HTTPException) as exc:
        await update_staff_requisition(1, StaffRequisitionUpdate(gm_decision="not_authorised"), current_user=USER)
    assert exc.value.status_code == 409


async def test_stale_version_save_is_refused(fake):
    fake["responses"] = {"staff_requisitions": [[header(version=3)]]}
    with pytest.raises(HTTPException) as exc:
        await update_staff_requisition(1, StaffRequisitionUpdate(justification="New text.", expected_version=2), current_user=USER)
    assert exc.value.status_code == 409
    assert [c for c in fake["calls"] if c["op"] == "update"] == []


async def test_out_of_scope_detail_is_not_found(fake):
    fake["responses"] = {
        "staff_requisitions": [[header()]],
        "staff_requisition_budget_lines": [[]],
        "staff_requisition_requested_lines": [[]],
    }
    with pytest.raises(HTTPException) as exc:
        await get_staff_requisition(1, current_user=SCOPED_MINING)
    assert exc.value.status_code == 404


async def test_delete_issued_is_refused(fake):
    fake["responses"] = {"staff_requisitions": [[header(status="issued")]]}
    with pytest.raises(HTTPException) as exc:
        await delete_staff_requisition(1, current_user=USER)
    assert exc.value.status_code == 409
