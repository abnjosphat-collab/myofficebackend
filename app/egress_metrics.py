"""Bounded PostgREST traffic counters. Record headers only, never response bodies."""

import logging
import re
import threading
import time

import httpx

logger = logging.getLogger("myoffice.egress")
_RESOURCE = re.compile(r"^/rest/v1/((?:rpc/)?[a-zA-Z_][a-zA-Z_0-9]*)/?$")
_LOCK = threading.Lock()
_WINDOW_SECONDS = 300
_MAX_RESOURCES = 128
_started = time.monotonic()
_counts: dict[str, dict[str, int]] = {}


def record_postgrest_response(response: httpx.Response) -> None:
    """Count responses by PostgREST resource, using the wire size when declared."""
    global _started
    match = _RESOURCE.fullmatch(response.request.url.path)
    if not match:
        return
    key = match.group(1)
    try:
        size = int(response.headers["content-length"])
    except (KeyError, ValueError):
        size = -1

    summary = None
    with _LOCK:
        elapsed = time.monotonic() - _started
        if elapsed >= _WINDOW_SECONDS:
            if _counts:
                summary = {name: dict(values) for name, values in _counts.items()}
            _counts.clear()
            _started = time.monotonic()
        if key not in _counts and len(_counts) >= _MAX_RESOURCES:
            key = "_other"
        counts = _counts.setdefault(key, {"responses": 0, "known_bytes": 0, "unknown_size_responses": 0})
        counts["responses"] += 1
        if size >= 0:
            counts["known_bytes"] += size
        else:
            counts["unknown_size_responses"] += 1
    if summary:
        logger.info("postgrest_egress window_seconds=%d resources=%s", round(elapsed), summary)
