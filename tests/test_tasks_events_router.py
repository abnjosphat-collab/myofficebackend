# tests/test_tasks_events_router.py — the manager-only Events & Tasks board.
#
# The CRUD shape (list/create/update/delete semantics) is already exhaustively
# covered by test_crud_router.py against the shared CrudRouter base class — this
# file tests what's new here: the whole-router manager+ gate (mirrors
# test_accounting_router.py's proven pattern for the identical shape) actually
# rejects an insufficient-role caller (403), not just an anonymous one (401,
# already covered by test_endpoint_auth.py) — plus the hand-written
# progress-comments sub-resource (not covered by the CrudRouter base tests
# since it isn't a CrudRouter route).

import pytest
from fastapi.testclient import TestClient
import app.routers.tasks_events as te


class _FakeAuthClient:
    def __init__(self, user):
        self._user = user

    def get_user(self, token):
        class R: pass
        r = R()
        r.user = self._user
        return r


class _FakeRpcResult:
    def __init__(self, data):
        self.data = data


class _FakeAuthSupabase:
    def __init__(self, user, role):
        self.auth = _FakeAuthClient(user)
        self._role = role

    def rpc(self, name, params):
        return self

    def execute(self):
        return _FakeRpcResult(self._role)


class _FakeAuthUser:
    def __init__(self, uid="u-1", email="a@b.com"):
        self.id = uid
        self.email = email
        self.factors = []  # real get_user populates this; [] = not MFA-enrolled


class _SelectResp:
    def __init__(self, rows):
        self.data = rows


class _FakeTable:
    def select(self, *a, **k): return self
    def order(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def limit(self, *a, **k): return self
    def range(self, *a, **k): return self
    def execute(self): return _SelectResp([])


class _FakeSupabase:
    def table(self, name):
        return _FakeTable()


def test_insufficient_role_is_403_not_401(monkeypatch):
    from app import auth as auth_mod
    from main import app

    monkeypatch.setattr(auth_mod, "supabase", _FakeAuthSupabase(_FakeAuthUser(), role="user"))
    client = TestClient(app)
    resp = client.get("/api/tasks-events", headers={"Authorization": "Bearer faketoken"})
    assert resp.status_code == 403, f"expected 403 for insufficient role, got {resp.status_code}: {resp.text}"


def test_manager_role_passes_the_gate(monkeypatch):
    from app import auth as auth_mod
    import app.crud_router as crud_mod
    from main import app

    monkeypatch.setattr(auth_mod, "supabase", _FakeAuthSupabase(_FakeAuthUser(), role="manager"))
    monkeypatch.setattr(crud_mod, "supabase", _FakeSupabase())
    client = TestClient(app)
    resp = client.get("/api/tasks-events", headers={"Authorization": "Bearer faketoken"})
    assert resp.status_code == 200, f"expected 200 for manager role, got {resp.status_code}: {resp.text}"


# ─── Progress comments ──────────────────────────────────────────────────────

class _FakeCommentsTable:
    def __init__(self, rows):
        self.rows = rows
        self.last_insert = None

    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def order(self, *a, **k): return self

    def insert(self, data):
        self.last_insert = data
        return self

    def execute(self):
        if self.last_insert is not None:
            row = {**self.last_insert, "id": len(self.rows) + 1}
            self.rows.append(row)
            return _SelectResp([row])
        return _SelectResp(self.rows)


class _FakeCommentsSupabase:
    def __init__(self, rows=None):
        self.table_obj = _FakeCommentsTable(rows or [])

    def table(self, name):
        return self.table_obj


@pytest.mark.asyncio
async def test_list_comments_returns_rows(monkeypatch):
    fake = _FakeCommentsSupabase(rows=[{"id": 1, "task_id": 5, "author": "A", "text": "started", "created_at": "t"}])
    monkeypatch.setattr(te, "supabase", fake)
    result = await te.list_comments(5)
    assert result == fake.table_obj.rows


@pytest.mark.asyncio
async def test_add_comment_inserts_and_returns_row(monkeypatch):
    fake = _FakeCommentsSupabase()
    monkeypatch.setattr(te, "supabase", fake)
    result = await te.add_comment(5, te.TaskEventComment(author="Jo", text="in progress"))
    assert result["task_id"] == 5
    assert result["text"] == "in progress"
    assert fake.table_obj.rows == [result]


# ─── Due reminders ──────────────────────────────────────────────────────────

class _FakeDueTable:
    """Applies eq/gte/lte filters over preset rows the way PostgREST would."""

    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self._limit = None

    def select(self, *a, **k): return self
    def eq(self, col, val): self.filters.append(("eq", col, val)); return self
    def gte(self, col, val): self.filters.append(("gte", col, val)); return self
    def lte(self, col, val): self.filters.append(("lte", col, val)); return self
    def order(self, *a, **k): return self
    def limit(self, n): self._limit = n; return self

    def execute(self):
        out = list(self.rows)
        for op, col, val in self.filters:
            if op == "eq":
                out = [r for r in out if r.get(col) == val]
            elif op == "gte":
                out = [r for r in out if r.get(col) and r[col] >= val]
            elif op == "lte":
                out = [r for r in out if r.get(col) and r[col] <= val]
        out.sort(key=lambda r: r.get("reminder_at") or "")
        if self._limit is not None:
            out = out[: self._limit]
        return _SelectResp(out)


class _FakeDueSupabase:
    def __init__(self, rows):
        self.table_obj = _FakeDueTable(rows)

    def table(self, name):
        assert name == "tasks_events"
        return self.table_obj


@pytest.mark.asyncio
async def test_due_reminders_returns_only_pending_items_inside_the_window(monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat()
    rows = [
        {"id": 1, "title": "due now", "status": "pending", "reminder_at": iso(now - timedelta(minutes=5))},
        {"id": 2, "title": "done already", "status": "completed", "reminder_at": iso(now - timedelta(minutes=5))},
        {"id": 3, "title": "later today", "status": "pending", "reminder_at": iso(now + timedelta(hours=3))},
        {"id": 4, "title": "too old", "status": "pending", "reminder_at": iso(now - timedelta(hours=5))},
        {"id": 5, "title": "no reminder", "status": "pending", "reminder_at": None},
    ]
    monkeypatch.setattr(te, "supabase", _FakeDueSupabase(rows))
    result = await te.due_reminders()
    assert [r["id"] for r in result] == [1]


@pytest.mark.asyncio
async def test_due_reminders_answers_empty_when_the_column_is_missing(monkeypatch):
    class _Boom:
        def table(self, name): raise Exception("column tasks_events.reminder_at does not exist")

    monkeypatch.setattr(te, "supabase", _Boom())
    assert await te.due_reminders() == []


def test_reminder_at_is_part_of_create_and_update_models():
    created = te.TaskEventCreate(title="Call stores", reminder_at="2026-12-26T07:00:00+00:00")
    assert created.model_dump()["reminder_at"] == "2026-12-26T07:00:00+00:00"
    updated = te.TaskEventUpdate(reminder_at=None)
    assert "reminder_at" in updated.model_dump(exclude_unset=True)  # explicit null clears the alarm
