# tests/test_maintenance_artisan_entries.py — per-artisan work entries on a work
# order (16 Dec 2026): each artisan appends their own account; entries are
# append-only and never overwrite the summary artisan report. Same recipe as
# test_maintenance_close.py: call the route coroutines against a fake supabase.
import asyncio

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app.routers.maintenance as m
from app.routers.maintenance import (
    ArtisanEntryCreate,
    add_work_order_artisan_entry,
    get_work_order_artisan_entries,
)


class _BrokenRedis:
    async def get(self, *a, **k): raise ConnectionError("no redis in tests")
    async def set(self, *a, **k): raise ConnectionError("no redis in tests")
    async def smembers(self, *a, **k): raise ConnectionError("no redis in tests")
    async def delete(self, *a, **k): raise ConnectionError("no redis in tests")


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    from app import cache as cache_mod
    monkeypatch.setattr(cache_mod, "redis_client", _BrokenRedis())


class _Resp:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, table_name, state):
        self.table_name = table_name
        self.state = state
        self._filters = []
        self._mode = "select"
        self._payload = None

    def select(self, *a, **k):
        self._mode = "select"
        return self

    def eq(self, col, val):
        self._filters.append((col, val))
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def insert(self, data):
        self._mode = "insert"
        self._payload = data
        return self

    def update(self, data):
        self._mode = "update"
        self._payload = data
        return self

    def delete(self):
        self._mode = "delete"
        return self

    def execute(self):
        table = self.state.setdefault(self.table_name, [])
        self.state.setdefault("calls", []).append(
            {"table": self.table_name, "mode": self._mode, "filters": list(self._filters), "payload": self._payload}
        )
        if self._mode == "insert":
            row = dict(self._payload)
            row["id"] = len(table) + 1
            row.setdefault("created_at", "2026-12-16T07:00:00+00:00")
            table.append(row)
            return _Resp([row])
        matches = [r for r in table if all(r.get(c) == v for c, v in self._filters)]
        if self._mode == "update":
            for r in matches:
                r.update(self._payload)
        return _Resp(matches)


class _FakeSupabase:
    def __init__(self, state):
        self.state = state

    def table(self, name):
        return _FakeQuery(name, self.state)


@pytest.fixture
def patch_supabase(monkeypatch):
    state = {}

    def _patch(work_orders=None, entries=None):
        state["work_orders"] = list(work_orders or [])
        state["work_order_artisan_entries"] = list(entries or [])
        monkeypatch.setattr(m, "supabase", _FakeSupabase(state))
        return state

    return _patch


@pytest.fixture(autouse=True)
def _no_events(monkeypatch):
    # The audit event write is not what these tests assert; keep it observable but harmless.
    monkeypatch.setattr(m, "append_event", lambda *a, **k: None)


def _user(**over):
    base = {"user_id": "u-1", "email": "artisan@mine.test", "role": "user"}
    base.update(over)
    return base


def _row(**over):
    base = {
        "id": 7, "work_order_number": "WO-00007", "equipment_info": "Pump A",
        "status": "in-progress", "work_done_details": "Summary report text.",
        "artisan_name": "First Artisan",
    }
    base.update(over)
    return base


def _run(coro):
    return asyncio.run(coro)


# --- the create model ---

def test_entry_model_trims_and_defaults():
    e = ArtisanEntryCreate(artisan_name="  Jane Fitter ", work_done=" Replaced the seal. ",
                           time_work_started=" 08:00 ", cause_of_failure=" ")
    assert e.artisan_name == "Jane Fitter"
    assert e.work_done == "Replaced the seal."
    assert e.time_work_started == "08:00"
    assert e.cause_of_failure is None
    assert e.entry_date is None


def test_entry_model_rejects_blank_name_or_work():
    with pytest.raises(ValidationError):
        ArtisanEntryCreate(artisan_name=" ", work_done="Did work")
    with pytest.raises(ValidationError):
        ArtisanEntryCreate(artisan_name="Jane", work_done="  ")


def test_entry_model_rejects_bad_date():
    with pytest.raises(ValidationError):
        ArtisanEntryCreate(artisan_name="Jane", work_done="Did work", entry_date="2026-13-40")


# --- POST: appends, never overwrites the summary report ---

def test_add_entry_appends_without_touching_the_work_order(patch_supabase):
    state = patch_supabase(work_orders=[_row()])
    created = _run(add_work_order_artisan_entry(
        7, ArtisanEntryCreate(artisan_name="Second Artisan", work_done="Helped fit the new seal.",
                              time_work_started="09:00", time_work_finished="11:30"), _user()))
    assert created["artisan_name"] == "Second Artisan"
    assert created["work_done"] == "Helped fit the new seal."
    assert created["time_work_started"] == "09:00"
    assert created["entry_date"]  # defaulted to today
    # The summary report on the work order row is untouched.
    assert state["work_orders"][0]["work_done_details"] == "Summary report text."
    assert state["work_orders"][0]["artisan_name"] == "First Artisan"
    assert not [c for c in state["calls"] if c["table"] == "work_orders" and c["mode"] == "update"]
    assert len(state["work_order_artisan_entries"]) == 1


def test_add_entry_keeps_an_explicit_date(patch_supabase):
    patch_supabase(work_orders=[_row()])
    created = _run(add_work_order_artisan_entry(
        7, ArtisanEntryCreate(artisan_name="Jane", work_done="Done.", entry_date="2026-12-10"), _user()))
    assert created["entry_date"] == "2026-12-10"
    assert created["author_user_id"] == "u-1"


def test_add_entry_on_missing_work_order_404s(patch_supabase):
    patch_supabase(work_orders=[])
    with pytest.raises(HTTPException) as ei:
        _run(add_work_order_artisan_entry(
            99, ArtisanEntryCreate(artisan_name="Jane", work_done="Done."), _user()))
    assert ei.value.status_code == 404


# --- GET: oldest first, only this job's entries ---

def test_list_entries_returns_only_this_jobs_oldest_first(patch_supabase):
    patch_supabase(
        work_orders=[_row()],
        entries=[
            {"id": 1, "work_order_id": 7, "artisan_name": "A", "work_done": "first"},
            {"id": 2, "work_order_id": 8, "artisan_name": "B", "work_done": "other job"},
            {"id": 3, "work_order_id": 7, "artisan_name": "C", "work_done": "second"},
        ],
    )
    got = _run(get_work_order_artisan_entries(7, _user()))
    assert [e["work_done"] for e in got] == ["first", "second"]


def test_list_entries_empty_when_none(patch_supabase):
    patch_supabase(work_orders=[_row()])
    assert _run(get_work_order_artisan_entries(7, _user())) == []
