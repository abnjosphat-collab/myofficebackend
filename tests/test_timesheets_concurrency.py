# tests/test_timesheets_concurrency.py — open-time expectation on the day editor (F-4).
#
# The editor sends the expectation captured when it OPENED: a timestamp for a saved
# row, explicit null for a day that was empty/derived then. The create endpoint's
# old unchecked upsert silently overwrote a row saved meanwhile; now it refuses
# (409) and leaves that row untouched. Absent expectation keeps legacy upsert.
import pytest
from fastapi.testclient import TestClient

from main import app
from app.auth import get_current_user
from app.routers import timesheets as timesheets_router

PAYLOAD = {"employee_id": 101, "date": "2026-08-18", "regular_hours": 8, "status": "work"}


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, rows):
        self.rows = rows
        self._filters = {}
        self._op = None
        self._payload = None

    def select(self, *args, **kwargs):
        self._op = "select"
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

    def eq(self, col, val):
        self._filters[col] = val
        return self

    def _match(self):
        return [r for r in self.rows
                if all(str(r.get(k)) == str(v) for k, v in self._filters.items())]

    def execute(self):
        if self._op == "select":
            return _Resp([dict(r) for r in self._match()])
        if self._op == "insert":
            row = dict(self._payload)
            row["id"] = max([r["id"] for r in self.rows], default=0) + 1
            self.rows.append(row)
            return _Resp([dict(row)])
        if self._op == "update":
            matched = self._match()
            for r in matched:
                r.update(self._payload)
            return _Resp([dict(matched[0])] if matched else [])
        if self._op == "delete":
            matched = self._match()
            for r in matched:
                self.rows.remove(r)
            return _Resp([dict(r) for r in matched])
        return _Resp([])


class _FakeSupabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "timesheets"
        return _Query(self.rows)


def _existing_row():
    return {"id": 5, "employee_id": 101, "date": "2026-08-18", "regular_hours": 4,
            "status": "work", "updated_at": "t1", "overtime_periods": []}


@pytest.fixture()
def client(monkeypatch):
    fake = _FakeSupabase([])
    monkeypatch.setattr(timesheets_router, "supabase", fake)
    monkeypatch.setitem(
        app.dependency_overrides, get_current_user,
        lambda: {"id": "conc-admin", "role": "admin", "email": "conc@example.invalid"},
    )
    return TestClient(app, raise_server_exceptions=False), fake


def test_create_without_existing_row(client):
    http, fake = client
    r = http.post("/api/timesheets", json=PAYLOAD)
    assert r.status_code == 200, r.text[:300]
    assert r.json()["action"] == "created"
    assert len(fake.rows) == 1


def test_create_expecting_absent_refuses_to_overwrite_a_newer_row(client):
    http, fake = client
    fake.rows.append(_existing_row())
    r = http.post("/api/timesheets", json={**PAYLOAD, "expected_updated_at": None})
    assert r.status_code == 409, r.text[:300]
    assert "filled this day" in r.json()["detail"]
    assert fake.rows[0]["regular_hours"] == 4  # untouched


def test_create_expecting_absent_succeeds_when_still_absent(client):
    http, fake = client
    r = http.post("/api/timesheets", json={**PAYLOAD, "expected_updated_at": None})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["action"] == "created"


def test_create_with_matching_expectation_updates(client):
    http, fake = client
    fake.rows.append(_existing_row())
    r = http.post("/api/timesheets", json={**PAYLOAD, "expected_updated_at": "t1"})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["action"] == "updated"
    assert fake.rows[0]["regular_hours"] == 8


def test_create_with_stale_expectation_is_refused(client):
    http, fake = client
    fake.rows.append(_existing_row())
    r = http.post("/api/timesheets", json={**PAYLOAD, "expected_updated_at": "t0"})
    assert r.status_code == 409, r.text[:300]
    assert fake.rows[0]["regular_hours"] == 4


def test_create_expecting_a_row_that_has_gone_is_refused(client):
    http, fake = client
    r = http.post("/api/timesheets", json={**PAYLOAD, "expected_updated_at": "t1"})
    assert r.status_code == 409, r.text[:300]
    assert fake.rows == []


def test_create_without_expectation_keeps_legacy_upsert(client):
    http, fake = client
    fake.rows.append(_existing_row())
    r = http.post("/api/timesheets", json=PAYLOAD)
    assert r.status_code == 200, r.text[:300]
    assert fake.rows[0]["regular_hours"] == 8


def test_patch_still_guards_on_expectation(client):
    http, fake = client
    fake.rows.append(_existing_row())
    stale = http.patch("/api/timesheets/5", json={"regular_hours": 9, "expected_updated_at": "t0"})
    assert stale.status_code == 409, stale.text[:300]
    assert fake.rows[0]["regular_hours"] == 4
    fresh = http.patch("/api/timesheets/5", json={"regular_hours": 9, "expected_updated_at": "t1"})
    assert fresh.status_code == 200, fresh.text[:300]
    assert fake.rows[0]["regular_hours"] == 9
