"""Shared Redis response caching uses synthetic records and mocked PostgREST."""

import asyncio
from datetime import date

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from starlette.concurrency import run_in_threadpool

from app import cache, shared_cache


class FakeRedis:
    """Emulates the three atomic Redis operations at their observable boundary."""

    def __init__(self):
        self.data = {}
        self.ttls = {}
        self.offline = False

    async def eval(self, script, numkeys, *args):
        if self.offline:
            raise ConnectionError("cache unavailable")
        keys, values = args[:numkeys], args[numkeys:]
        if script == shared_cache._READ:
            version_key, prefix = keys
            new_version, lease = values
            version = self.data.setdefault(version_key, new_version)
            key = f"{prefix}:{version}"
            if key in self.data:
                return ("hit", version, self.data[key])
            if key + ":lease" in self.data:
                return ("wait", version)
            self.data[key + ":lease"] = lease
            return ("fill", version)
        if script == shared_cache._PUBLISH:
            version_key, key = keys
            version, lease, value, ttl = values
            if self.data.get(version_key) == version and self.data.get(key + ":lease") == lease:
                self.data[key] = value
                self.ttls[key] = ttl
                return 1
            return 0
        if script == shared_cache._RELEASE:
            if self.data.get(keys[0]) == values[0]:
                self.data.pop(keys[0])
        return 0

    async def mset(self, values):
        if self.offline:
            raise ConnectionError("cache unavailable")
        self.data.update(values)


@pytest.fixture
def redis(monkeypatch):
    store = FakeRedis()
    monkeypatch.setattr(cache, "redis_client", store)
    monkeypatch.setenv("MYOFFICE_SHARED_CACHE", "on")
    monkeypatch.setattr(shared_cache, "_pending", {})
    return store


def db_write(table: str, status: int = 200):
    response = httpx.Response(
        status,
        request=httpx.Request("PATCH", f"https://fixture.invalid/rest/v1/{table}"),
    )
    shared_cache.record_postgrest_write(response)


async def test_same_register_from_two_clients_and_authorization_isolation(redis):
    app = FastAPI()
    app.middleware("http")(shared_cache.track_writes)
    calls = []

    async def authorize(authorization: str = ""):
        if not authorization:
            raise HTTPException(401)
        return {"user_id": "viewer", "scope": {"department": authorization}}

    @app.get("/register")
    @shared_cache.shared_cached("personnel", shared_cache.REGISTER_TTL)
    async def list_rows(department: str, current_user: dict = Depends(authorize)):
        calls.append((department, current_user["scope"]["department"]))
        return [{"id": len(calls)}]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as pc_a:
        async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as pc_b:
            first = await pc_a.get("/register?department=Mining&authorization=Mining")
            repeated = await pc_b.get("/register?authorization=Mining&department=Mining")
            other_scope = await pc_b.get("/register?department=Mining&authorization=Engineering")
            denied = await pc_b.get("/register?department=Mining")
    assert first.json() == repeated.json() == [{"id": 1}]
    assert other_scope.json() == [{"id": 2}]
    assert denied.status_code == 401
    assert calls == [("Mining", "Mining"), ("Mining", "Engineering")]


async def test_write_refreshes_affected_families_and_ignores_failed_writes(redis):
    runs = {"overtime": 0, "timesheets": 0, "equipment": 0}
    caller = {"user_id": "a", "role": "manager"}
    readers = {}

    for family in runs:
        def reader_for(name):
            @shared_cache.shared_cached(name, 300)
            async def read(current_user: dict, period: date):
                runs[name] += 1
                return [runs[name]]
            return read
        readers[family] = reader_for(family)

    async def load():
        return [await read(caller, date(2026, 12, 5)) for read in readers.values()]

    async def write(_request):
        await run_in_threadpool(db_write, "overtime")
        db_write("equipment", 409)
        db_write("usage_events")
        return "done"

    assert await load() == [[1], [1], [1]]
    assert await shared_cache.track_writes(None, write) == "done"
    assert await load() == [[2], [2], [1]]


async def test_parallel_misses_coalesce_and_a_superseded_fill_is_not_stored(redis):
    caller = {"user_id": "a"}
    calls = 0
    filling = asyncio.Event()
    finish = asyncio.Event()

    @shared_cache.shared_cached("leaves", 300)
    async def read(current_user):
        nonlocal calls
        calls += 1
        if calls == 1:
            filling.set()
            await finish.wait()
        return [calls]

    async def write(_request):
        db_write("leaves")

    first = asyncio.create_task(read(caller))
    await filling.wait()
    parallel = [asyncio.create_task(read(caller)) for _ in range(3)]
    await shared_cache.track_writes(None, write)
    finish.set()
    assert await first == [1]
    assert await asyncio.gather(*parallel) == [[2], [2], [2]]
    assert calls == 2


async def test_failed_invalidation_is_retried_before_using_redis_again(redis, monkeypatch):
    caller = {"user_id": "a"}
    calls = 0

    @shared_cache.shared_cached("ppe", 300)
    async def read(current_user):
        nonlocal calls
        calls += 1
        return [calls]

    async def write(_request):
        db_write("ppe_records")

    assert await read(caller) == [1]
    redis.offline = True
    await shared_cache.track_writes(None, write)
    assert await read(caller) == [2]
    redis.offline = False
    monkeypatch.setattr(cache, "_redis_down_until", 0.0)
    assert await read(caller) == [3]
    assert await read(caller) == [3]


async def test_oversized_or_failed_reads_and_disabled_flag_do_not_fill(redis, monkeypatch):
    caller = {"user_id": "a"}
    answers = [HTTPException(503), ["x" * 20], [2], [3], [4]]
    monkeypatch.setattr(shared_cache, "_MAX_VALUE_BYTES", 10)

    @shared_cache.shared_cached("personnel", 300)
    async def read(current_user):
        answer = answers.pop(0)
        if isinstance(answer, HTTPException):
            raise answer
        return answer

    with pytest.raises(HTTPException):
        await read(caller)
    assert await read(caller) == ["x" * 20]
    assert await read(caller) == await read(caller) == [2]
    monkeypatch.setenv("MYOFFICE_SHARED_CACHE", "off")
    assert await read(caller) == [3]
    assert await read(caller) == [4]


async def test_reenable_with_new_epoch_cannot_serve_stale_data(redis, monkeypatch):
    calls = 0

    @shared_cache.shared_cached("equipment", 300)
    async def read(current_user):
        nonlocal calls
        calls += 1
        return calls

    caller = {"user_id": "a"}
    assert await read(caller) == 1
    monkeypatch.setenv("MYOFFICE_SHARED_CACHE", "off")
    assert await read(caller) == 2
    monkeypatch.setenv("MYOFFICE_SHARED_CACHE_EPOCH", "next-release")
    monkeypatch.setenv("MYOFFICE_SHARED_CACHE", "on")
    assert await read(caller) == await read(caller) == 3
