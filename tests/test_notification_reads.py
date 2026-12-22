# tests/test_notification_reads.py — durable bell read state helpers: dedupe for
# idempotent re-posts and prune-to-newest-K logic (routers/notifications.py).
import asyncio

from app.routers.notifications import KEEP, _dedupe, _prune_ids, mark_reads, ReadMark


def test_dedupe_trims_drops_blanks_and_repeats():
    assert _dedupe([" a ", "b", "a", "", "  ", "b"]) == ["a", "b"]


def test_prune_ids_keeps_newest():
    rows = [{"notif_id": f"n{i}"} for i in range(10)]  # newest first
    assert _prune_ids(rows, keep=3) == [f"n{i}" for i in range(3, 10)]


def test_prune_ids_nothing_to_prune():
    assert _prune_ids([{"notif_id": "n1"}], keep=500) == []


def test_mark_reads_empty_is_a_noop_without_db():
    result = asyncio.run(mark_reads(ReadMark(ids=[]), current_user={"user_id": "u1"}))
    assert result == {"saved": 0}


def test_retention_and_payload_limit_cover_a_large_backlog():
    # 500 was too small: marks aged out while their items were still live.
    assert KEEP >= 5000
    body = ReadMark(ids=[f"n{i}" for i in range(501)])
    assert len(body.ids) == 501
