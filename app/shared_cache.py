"""Versioned, authorization-scoped responses on the existing Redis connection."""

import asyncio
from contextvars import ContextVar
from functools import wraps
from hashlib import sha256
from inspect import signature
import json
import os
import re
from typing import Any, Awaitable, cast
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from fastapi import Request
from fastapi.encoders import jsonable_encoder

from app import cache
from app.scope import viewer_scope

LOOKUP_TTL = 30 * 60
REGISTER_TTL = 5 * 60
_MAX_VALUE_BYTES = 512 * 1024
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_RESOURCE = re.compile(r"^/rest/v1/((?:rpc/)?[a-zA-Z_][a-zA-Z_0-9]*)/?$")
_writes: ContextVar[set[str] | None] = ContextVar("shared_cache_writes", default=None)
_force_origin: ContextVar[bool] = ContextVar("shared_cache_origin_read", default=False)
_pending: dict[str, str] = {}
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_counters = {"hits": 0, "fills": 0, "bypasses": 0, "invalidations": 0, "oversized": 0}

# A single dependency registry covers normal writes, bulk operations, and
# cross-module writes. Auth RPCs and telemetry have no register side effects.
_DEPENDENCIES = {
    "employees": ("personnel", "ppe", "overtime", "leaves", "timesheets", "work_orders", "breakdowns", "equipment", "stock_issues"),
    "equipment": ("equipment", "work_orders", "breakdowns"),
    "work_orders": ("work_orders", "breakdowns"),
    "breakdowns": ("breakdowns", "work_orders"),
    "ppe_records": ("ppe",),
    "ppe_events": ("ppe",),
    "ppe_matrix": ("ppe",),
    "ppe_requirements": ("ppe",),
    "overtime": ("overtime", "leaves", "timesheets"),
    "leaves": ("leaves", "overtime", "timesheets"),
    "timesheets": ("timesheets",),
    "spares": ("spares", "stock_issues"),
    "stock_issues": ("spares", "stock_issues"),
    "rpc/sync_issue_item_prices": ("stock_issues",),
}

# The lease coalesces fills across workers. Both the lease and namespace
# token are checked at publish time, so a read predating a write cannot
# restore the prior result. Random tokens also keep evicted epochs safe.
_READ = """
local version = redis.call('GET', KEYS[1])
if not version then
  version = ARGV[1]
  redis.call('SET', KEYS[1], version)
end
local key = KEYS[2] .. ':' .. version
local hit = redis.call('GET', key)
if hit then return {'hit', version, hit} end
if redis.call('SET', key .. ':lease', ARGV[2], 'NX', 'PX', 5000) then
  return {'fill', version}
end
return {'wait', version}
"""

_PUBLISH = """
if redis.call('GET', KEYS[1]) == ARGV[1]
    and redis.call('GET', KEYS[2] .. ':lease') == ARGV[2] then
  redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[4])
  return 1
end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def enabled() -> bool:
    """Return whether the backend shared cache is enabled for this deploy."""
    return os.environ.get("MYOFFICE_SHARED_CACHE", "").lower() in {"1", "true", "on"}


def stats() -> dict[str, int]:
    """Return aggregate shared-cache operation counters."""
    return dict(_counters)


def origin_read_is_active() -> bool:
    """Return whether a shared-cache fill must bypass legacy response caching."""
    return _force_origin.get()


def record_postgrest_write(response: httpx.Response) -> None:
    """Record successful writes to cache dependencies in the current request."""
    writes = _writes.get()
    if writes is None or not response.is_success or response.request.method not in _WRITE_METHODS:
        return
    match = _RESOURCE.fullmatch(response.request.url.path)
    if match:
        writes.update(_DEPENDENCIES.get(match.group(1), ()))


def _prefix() -> str:
    epoch = os.environ.get("MYOFFICE_SHARED_CACHE_EPOCH", "initial")
    digest = sha256(epoch.encode()).hexdigest()[:16]
    return f"myoffice:response:v2:{digest}"


def _version_key(namespace: str) -> str:
    return f"{_prefix()}:version:{namespace}"


async def _flush_pending() -> bool:
    if not cache._redis_up():
        return False
    if not _pending:
        return True
    pending = dict(_pending)
    try:
        await cache.redis_client.mset({_version_key(key): uuid4().hex for key in pending})
    except Exception as exc:
        cache._mark_redis_down("shared cache invalidation", exc)
        return False
    for key, value in pending.items():
        if _pending.get(key) == value:
            _pending.pop(key)
    return not _pending


async def track_writes(request, call_next):
    """Invalidate only families touched by the request's confirmed database writes."""
    if not enabled():
        return await call_next(request)
    touched: set[str] = set()
    context = _writes.set(touched)
    try:
        return await call_next(request)
    finally:
        _writes.reset(context)
        if touched:
            _pending.update({key: uuid4().hex for key in touched})
            _counters["invalidations"] += len(touched)
            await asyncio.shield(_flush_pending())


def _storage_key(namespace, endpoint, caller, params) -> str:
    identity = {
        "id": caller["user_id"],
        "scope": viewer_scope(caller),
        "policy": {k: caller.get(k) for k in ("role", "permissions", "modules", "email", "name", "department")},
    }
    payload = json.dumps(jsonable_encoder([identity, params]), sort_keys=True, separators=(",", ":"))
    return f"{_prefix()}:{namespace}:{endpoint}:{sha256(payload.encode()).hexdigest()}"


async def _origin(load):
    context = _force_origin.set(True)
    try:
        return await load()
    finally:
        _force_origin.reset(context)


async def _eval(script: str, key_count: int, *args: str) -> Any:
    # redis-py shares these annotations with its synchronous client.
    return await cast(Awaitable[Any], cache.redis_client.eval(script, key_count, *args))


async def _load(namespace, key, ttl, load):
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    async with lock:
        if not await _flush_pending():
            _counters["bypasses"] += 1
            return await load()
        token = uuid4().hex
        version_key = _version_key(namespace)
        result = ("wait", "")
        try:
            for attempt in range(25):
                result = await _eval(_READ, 2, version_key, key, uuid4().hex, token)
                if result[0] != "wait":
                    break
                await asyncio.sleep(0.05)
        except Exception as exc:
            cache._mark_redis_down("shared cache read", exc)
            _counters["bypasses"] += 1
            return await load()

        state, version, *rest = result
        if state == "hit":
            try:
                value = json.loads(rest[0])
            except (IndexError, TypeError, ValueError):
                return await _origin(load)
            _counters["hits"] += 1
            return value
        if state != "fill":
            _counters["bypasses"] += 1
            return await _origin(load)

        entry_key = f"{key}:{version}"
        try:
            value = await _origin(load)
            try:
                payload = json.dumps(jsonable_encoder(value), separators=(",", ":"))
                if len(payload.encode()) <= _MAX_VALUE_BYTES:
                    if await _eval(_PUBLISH, 2, version_key, entry_key, version, token, payload, str(ttl)):
                        _counters["fills"] += 1
                else:
                    _counters["oversized"] += 1
            except (TypeError, ValueError):
                pass  # The original API response still goes out.
            except Exception as exc:
                cache._mark_redis_down("shared cache publish", exc)
            return value
        finally:
            if cache._redis_up():
                try:
                    await _eval(_RELEASE, 1, f"{entry_key}:lease", token)
                except Exception as exc:
                    cache._mark_redis_down("shared cache lease release", exc)


def shared_cached(namespace: str, ttl: int):
    """Cache an authorized GET using the complete filter and permission context."""
    def decorate(fn):
        contract = signature(fn)

        @wraps(fn)
        async def wrapped(*args, **kwargs):
            async def load():
                return await fn(*args, **kwargs)

            if not enabled():
                return await load()
            params = dict(contract.bind(*args, **kwargs).arguments)
            caller = params.pop("current_user", None)
            if not isinstance(caller, dict) or not caller.get("user_id"):
                return await load()
            request = params.get("request")
            if request is not None and isinstance(request, Request):
                params["request"] = list(request.query_params.multi_items())
            try:
                key = _storage_key(namespace, fn.__name__, caller, params)
            except (TypeError, ValueError):
                return await load()
            return await _load(namespace, key, LOOKUP_TTL if params.get("view") == "lookup" else ttl, load)

        return wrapped
    return decorate
