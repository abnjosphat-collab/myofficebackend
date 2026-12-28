# tests/test_overtime_bulk_create.py — bulk overtime reconciliation: one submit saves only the
# missing valid requests, recognises matching existing ones as already saved (untouched), and
# keeps genuine conflicts for review. The server is authoritative; the browser's loaded list
# never decides. Stateful fake supabase (narrow per-person queries over an in-memory table).
import copy
from datetime import date, timedelta

import httpx
import pytest
from fastapi import HTTPException

from app.routers import overtime as overtime_mod
from app.routers.overtime import OvertimeCreate

ADMIN = {"role": "admin", "id": 1}
DAY = "2026-11-02"


def _existing(row_id, employee_id, over=None):
    row = {
        "id": row_id, "employee_name": f"Person {employee_id}", "employee_id": employee_id,
        "employee_db_id": None, "position": "Fitter", "department": "Mining",
        "cost_centre": "Engineering", "overtime_type": "regular", "planning_status": "planned",
        "payout_method": "cash", "date": DAY, "start_time": "17:00", "end_time": "19:00",
        "hours": None, "reason": "Crew cover", "contact_number": "", "emergency_contact": "",
        "notes": "", "spares_used": [], "status": "pending",
        "applied_date": "2026-11-02T19:05:00",
    }
    row.update(over or {})
    return row


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.filters = []
        self.op = "select"
        self.payload = None
        self.limit_n = None

    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def in_(self, col, vals):
        self.filters.append((col, list(vals)))
        return self

    def is_(self, col, val):
        self.filters.append((col, None if val == "null" else val))
        return self

    def limit(self, n):
        self.limit_n = n
        return self

    def order(self, *a, **k):
        return self

    def insert(self, data):
        self.op = "insert"
        self.payload = data
        return self

    def _matches(self, row):
        for col, val in self.filters:
            if isinstance(val, list):
                if row.get(col) not in val:
                    return False
            elif row.get(col) != val:
                return False
        return True

    def execute(self):
        db = self.db
        if self.op == "insert":
            cfg = db.cfg
            row = copy.deepcopy(self.payload)
            row["id"] = db.next_id
            db.next_id += 1
            db.tables[self.table].append(row)
            for hook in list(cfg.get("after_insert_hooks", [])):
                hook(db, row)
            if cfg.pop("transport_after_insert", False):
                raise httpx.ReadError("response lost")
            return _Resp([copy.deepcopy(row)])
        rows = [copy.deepcopy(r) for r in db.tables[self.table] if self._matches(r)]
        if self.limit_n:
            rows = rows[: self.limit_n]
        return _Resp(rows)


class _FakeDB:
    def __init__(self, cfg=None):
        self.tables = {"overtime": [], "employees": []}
        self.next_id = 100
        self.cfg = cfg or {}

    def table(self, name):
        return _Query(self, name)


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDB()
    monkeypatch.setattr(overtime_mod, "supabase", fake)
    monkeypatch.setattr(overtime_mod, "has_columns", lambda *a, **k: True)
    return fake


def _seed(db, *rows):
    for r in rows:
        db.tables["overtime"].append(copy.deepcopy(r))
        db.next_id = max(db.next_id, r["id"] + 1)


def _bulk(**kw):
    mod = overtime_mod
    body = {
        "date": DAY, "start_time": "17:00", "end_time": "19:00", "overtime_type": "regular",
        "planning_status": "planned", "payout_method": "cash", "cost_centre": "Engineering",
        "reason": "Crew cover", "notes": "",
    }
    body.update(kw)
    return mod.BulkCreateRequest(**body)


def _person(employee_id, over=None):
    p = {
        "ref": employee_id, "employee_name": f"Person {employee_id}", "employee_id": employee_id,
        "position": "Fitter", "department": "Mining", "contact_number": "",
    }
    p.update(over or {})
    return p


def _run(db, body, user=ADMIN):
    return overtime_mod._bulk_create_overtime(body, user)


def _outcomes(result):
    return {o["ref"]: o for o in result["outcomes"]}


# ─── Reproduction of the reported behaviour against today's single-create path ───

def test_reproduction_repeat_single_creates_conflict_for_every_existing_person(db):
    _seed(db, *[_existing(i, f"C00{i}") for i in range(1, 5)])
    refused = 0
    for i in range(1, 5):
        payload = OvertimeCreate(
            employee_name=f"Person C00{i}", employee_id=f"C00{i}", position="Fitter",
            department="Mining", cost_centre="Engineering", overtime_type="regular",
            planning_status="planned", payout_method="cash", date=DAY,
            start_time="17:00", end_time="19:00", reason="Crew cover",
        )
        with pytest.raises(HTTPException) as caught:
            overtime_mod._create_overtime(payload, ADMIN)
        assert caught.value.status_code == 409
        refused += 1
    # Today's behaviour the brief reports: 0 saved, 4 refused as "not saved".
    assert refused == 4
    assert len(db.tables["overtime"]) == 4


# ─── The required mixed outcome ───

def test_mixed_crew_saves_only_missing_and_reconciles_existing(db):
    existing = [_existing(i, f"C00{i}") for i in range(4, 8)]
    _seed(db, *existing)
    before = copy.deepcopy(db.tables["overtime"])
    body = _bulk(people=[_person(f"C00{i}") for i in range(1, 8)])
    result = _run(db, body)
    out = _outcomes(result)
    assert result["counts"] == {"saved": 3, "already_saved": 4, "needs_review": 0, "failed": 0, "uncertain": 0}
    assert [out[f"C00{i}"]["outcome"] for i in range(1, 4)] == ["saved"] * 3
    assert [out[f"C00{i}"]["outcome"] for i in range(4, 8)] == ["already_saved"] * 4
    assert len(db.tables["overtime"]) == 7
    # The four existing requests are untouched.
    assert [r for r in db.tables["overtime"] if r["id"] < 100] == before
    for i in range(4, 8):
        assert out[f"C00{i}"]["existing"]["id"] == i


def test_repeat_submission_saves_nothing_and_reports_all_already_saved(db):
    body = _bulk(people=[_person(f"C00{i}") for i in range(1, 8)])
    first = _run(db, body)
    assert first["counts"]["saved"] == 7
    total = len(db.tables["overtime"])
    second = _run(db, _bulk(people=[_person(f"C00{i}") for i in range(1, 8)]))
    assert second["counts"] == {"saved": 0, "already_saved": 7, "needs_review": 0, "failed": 0, "uncertain": 0}
    assert len(db.tables["overtime"]) == total


def test_all_existing_seven_report_already_saved_with_no_writes(db):
    _seed(db, *[_existing(i, f"C00{i}") for i in range(1, 8)])
    result = _run(db, _bulk(people=[_person(f"C00{i}") for i in range(1, 8)]))
    assert result["counts"]["already_saved"] == 7
    assert result["counts"]["saved"] == 0
    assert len(db.tables["overtime"]) == 7


# ─── Needs review: genuine conflicts stay actionable, never auto-saved ───

def test_partial_overlap_needs_review_and_keeps_existing_reference(db):
    _seed(db, _existing(5, "C005", {"start_time": "18:00", "end_time": "20:00"}))
    result = _run(db, _bulk(people=[_person("C005")]))
    out = _outcomes(result)["C005"]
    assert out["outcome"] == "needs_review"
    assert out["existing"]["id"] == 5
    assert "18:00" in out["reason"]
    assert len(db.tables["overtime"]) == 1


def test_same_window_differing_cost_centre_needs_review(db):
    _seed(db, _existing(5, "C005", {"cost_centre": "Projects"}))
    result = _run(db, _bulk(people=[_person("C005")]))
    out = _outcomes(result)["C005"]
    assert out["outcome"] == "needs_review"
    assert out["existing"]["id"] == 5
    assert len(db.tables["overtime"]) == 1


def test_same_window_differing_reason_needs_review(db):
    _seed(db, _existing(5, "C005", {"reason": "Different job"}))
    result = _run(db, _bulk(people=[_person("C005")]))
    assert _outcomes(result)["C005"]["outcome"] == "needs_review"
    assert len(db.tables["overtime"]) == 1


def test_reason_whitespace_and_case_do_not_block_equivalence(db):
    _seed(db, _existing(5, "C005", {"reason": "  crew   COVER "}))
    result = _run(db, _bulk(people=[_person("C005")]))
    assert _outcomes(result)["C005"]["outcome"] == "already_saved"


# ─── Status eligibility: the server's existing live rule ───

def test_rejected_existing_does_not_count_and_new_request_saves(db):
    _seed(db, _existing(5, "C005", {"status": "rejected"}))
    result = _run(db, _bulk(people=[_person("C005")]))
    assert _outcomes(result)["C005"]["outcome"] == "saved"
    assert len(db.tables["overtime"]) == 2


def test_approved_existing_is_already_saved_and_unchanged(db):
    _seed(db, _existing(5, "C005", {"status": "approved"}))
    before = copy.deepcopy(db.tables["overtime"])
    result = _run(db, _bulk(people=[_person("C005")]))
    out = _outcomes(result)["C005"]
    assert out["outcome"] == "already_saved"
    assert out["existing"]["status"] == "approved"
    assert db.tables["overtime"] == before


# ─── Identity: other people never block; numberless employees reconcile ───

def test_another_persons_request_does_not_block(db):
    _seed(db, _existing(5, "C005"))
    result = _run(db, _bulk(people=[_person("C006")]))
    assert _outcomes(result)["C006"]["outcome"] == "saved"


def test_employee_without_mine_number_reconciles_by_register_id(db):
    db.tables["employees"].append({"id": 303, "employee_id": None, "first_name": "Riley",
                                    "last_name": "Morgan", "archived": False})
    _seed(db, _existing(9, "", {"employee_id": None, "employee_db_id": 303,
                                "employee_name": "Riley Morgan"}))
    person = _person("row:303", {"ref": "row:303", "employee_name": "Riley Morgan",
                                 "employee_id": "", "employee_db_id": 303})
    result = _run(db, _bulk(people=[person]))
    out = _outcomes(result)["row:303"]
    assert out["outcome"] == "already_saved"
    assert out["existing"]["id"] == 9
    assert len(db.tables["overtime"]) == 1


# ─── Overnight windows use the same shift-date rule ───

def test_overnight_window_reconciles_as_already_saved(db):
    _seed(db, _existing(5, "C005", {"start_time": "22:00", "end_time": "06:00"}))
    result = _run(db, _bulk(start_time="22:00", end_time="06:00", people=[_person("C005")]))
    assert _outcomes(result)["C005"]["outcome"] == "already_saved"
    assert len(db.tables["overtime"]) == 1


# ─── Hours-only: equal hours never prove sameness ───

def _hours_body(hours, people):
    return _bulk(start_time=None, end_time=None, hours=hours, people=people)


def test_hours_only_equal_hours_same_date_is_ambiguous_needs_review(db):
    _seed(db, _existing(5, "C005", {"start_time": None, "end_time": None, "hours": 3}))
    result = _run(db, _hours_body(3, [_person("C005")]))
    out = _outcomes(result)["C005"]
    assert out["outcome"] == "needs_review"
    assert out["existing"]["id"] == 5
    assert len(db.tables["overtime"]) == 1


def test_hours_only_different_hours_saves_as_today(db):
    _seed(db, _existing(5, "C005", {"start_time": None, "end_time": None, "hours": 3}))
    result = _run(db, _hours_body(2, [_person("C005")]))
    assert _outcomes(result)["C005"]["outcome"] == "saved"
    assert len(db.tables["overtime"]) == 2


# ─── Per-person failures don't block valid people; shared failures block all ───

def test_person_without_position_fails_alone_valid_person_saves(db):
    body = _bulk(people=[_person("C001"), _person("C002", {"ref": "C002", "position": ""})])
    result = _run(db, body)
    out = _outcomes(result)
    assert out["C001"]["outcome"] == "saved"
    assert out["C002"]["outcome"] == "failed"
    assert "position" in out["C002"]["reason"].lower()
    assert len(db.tables["overtime"]) == 1


def test_future_window_blocks_whole_batch_before_any_write(db):
    future_day = (date.today() + timedelta(days=3)).isoformat()
    body = _bulk(date=future_day, people=[_person("C001"), _person("C002")])
    with pytest.raises(HTTPException) as caught:
        _run(db, body)
    assert caught.value.status_code == 422
    assert db.tables["overtime"] == []


def test_archived_employee_fails_for_that_person_only(db):
    db.tables["employees"].append({"id": 404, "employee_id": "C404", "first_name": "Old",
                                    "last_name": "Timer", "archived": True})
    people = [_person("C001"), _person("row:404", {"ref": "row:404", "employee_id": "",
                                                   "employee_db_id": 404})]
    result = _run(db, _bulk(people=people))
    out = _outcomes(result)
    assert out["C001"]["outcome"] == "saved"
    assert out["row:404"]["outcome"] == "failed"


# ─── Lost response after save: reconcile from server evidence, never replay ───

def test_lost_response_after_insert_recovers_as_saved(db):
    db.cfg["transport_after_insert"] = True
    result = _run(db, _bulk(people=[_person("C001")]))
    out = _outcomes(result)["C001"]
    assert out["outcome"] == "saved"
    assert len(db.tables["overtime"]) == 1


def test_lost_response_without_commit_is_uncertain(db):
    # The insert is attempted, the response is lost, and no row was committed.
    db.cfg["transport_after_insert"] = True

    def never_committed(db_, row):
        db_.tables["overtime"].remove(row)

    db.cfg["after_insert_hooks"] = [never_committed]
    result = _run(db, _bulk(people=[_person("C001")]))
    out = _outcomes(result)["C001"]
    assert out["outcome"] == "uncertain"
    assert db.tables["overtime"] == []


# ─── Scope: out-of-scope matches stay private ───

def test_out_of_scope_match_is_generic_needs_review_without_details(db, monkeypatch):
    _seed(db, _existing(5, "C005"))
    monkeypatch.setattr(overtime_mod, "row_visible", lambda *a, **k: False)
    scoped = {"role": "clerk", "id": 7, "scope": {"kind": "section", "value": "Electrical"}}
    monkeypatch.setattr(overtime_mod, "person_ids_for", lambda *a, **k: {})
    monkeypatch.setattr(overtime_mod, "stamp_create", lambda *a, **k: None)
    result = _run(db, _bulk(people=[_person("C005")]), user=scoped)
    out = _outcomes(result)["C005"]
    assert out["outcome"] == "needs_review"
    assert out["existing"] is None
    assert "2026" not in out["reason"] and "#5" not in out["reason"]
    assert len(db.tables["overtime"]) == 1


# ─── A second clerk committing between this submit's people reconciles too ───

def test_concurrent_clerk_commit_between_people_is_recognised(db):
    def clerk_a_saves_second_person(db_, row):
        if row.get("employee_id") == "C001":
            db_.tables["overtime"].append(_existing(50, "C002"))
    db.cfg["after_insert_hooks"] = [clerk_a_saves_second_person]
    result = _run(db, _bulk(people=[_person("C001"), _person("C002")]))
    out = _outcomes(result)
    assert out["C001"]["outcome"] == "saved"
    assert out["C002"]["outcome"] == "already_saved"
    assert len([r for r in db.tables["overtime"] if r["employee_id"] == "C002"]) == 1
