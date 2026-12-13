# tests/test_employees_profile_contact.py — reviewed profile-contact patch:
# manager-only, field-scoped id_number/email writes guarded by the review
# snapshot (expected current value + expected_updated_at). Fill and replace
# are allowed only against a matching snapshot; an already-applied value is
# a no-op; stale or spoiled snapshots and cross-employee clashes are 409s.

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app.routers.employees as emp_mod
from app.routers.employees import ProfileContactPatch, update_employee_profile_contact


class _BrokenRedis:
    async def get(self, *a, **k): raise ConnectionError("no redis in tests")
    async def set(self, *a, **k): raise ConnectionError("no redis in tests")
    async def sadd(self, *a, **k): raise ConnectionError("no redis in tests")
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
    def __init__(self, table_name, calls, queue):
        self.table_name = table_name
        self._calls = calls
        self._queue = queue
        self._filters = []
        self._op = "select"
        self._payload = None

    def select(self, *a, **k): return self
    def eq(self, col, val): self._filters.append(("eq", col, val)); return self
    def neq(self, col, val): self._filters.append(("neq", col, val)); return self
    def ilike(self, col, val): self._filters.append(("ilike", col, val)); return self
    def update(self, data):
        self._op = "update"; self._payload = data; return self

    def execute(self):
        self._calls.append({
            "table": self.table_name, "op": self._op,
            "filters": list(self._filters), "payload": self._payload,
        })
        return _Resp(self._queue.pop(0))


class _FakeSupabase:
    def __init__(self, calls, queue):
        self._calls = calls
        self._queue = queue

    def table(self, name):
        return _FakeQuery(name, self._calls, self._queue)


@pytest.fixture
def patch_supabase(monkeypatch):
    def _patch(responses):
        calls = []
        monkeypatch.setattr(emp_mod, "supabase", _FakeSupabase(calls, list(responses)))
        return calls
    return _patch


MANAGER = {"role": "manager", "email": "boss@example.co.zw"}
STAMP = "2026-12-01T08:00:00+00:00"


def _existing(**over):
    row = {
        "id": 7, "employee_id": "C7", "first_name": "Test", "last_name": "Person",
        "section": "Mechanical", "department": "Engineering", "designation": "Fitter",
        "id_number": "", "email": "", "phone": "", "archived": False,
        "updated_at": STAMP, "date_of_engagement": None,
    }
    row.update(over)
    return row


def _updates(calls):
    return [c for c in calls if c["op"] == "update"]


async def test_fills_blank_email(patch_supabase):
    calls = patch_supabase([[_existing()], [], [_existing(email="new@dallaglio.co.zw")]])
    body = ProfileContactPatch(email="new@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="")
    result = await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert result["email"] == "new@dallaglio.co.zw"
    payload = _updates(calls)[0]["payload"]
    assert payload["email"] == "new@dallaglio.co.zw"
    assert set(payload) <= {"email", "updated_at"}


async def test_replaces_differing_email_against_matching_snapshot(patch_supabase):
    calls = patch_supabase([
        [_existing(email="dummy@example.com")], [], [_existing(email="real@dallaglio.co.zw")],
    ])
    body = ProfileContactPatch(
        email="real@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="dummy@example.com")
    result = await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert result["email"] == "real@dallaglio.co.zw"
    assert _updates(calls)[0]["payload"]["email"] == "real@dallaglio.co.zw"


async def test_replaces_national_id_preserving_leading_zeros(patch_supabase):
    calls = patch_supabase([
        [_existing(id_number="99-111111-A99")], [], [_existing(id_number="05-129066-W70")],
    ])
    body = ProfileContactPatch(
        id_number="05-129066-W70", expected_updated_at=STAMP, expected_id_number="99-111111-A99")
    await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert _updates(calls)[0]["payload"]["id_number"] == "05-129066-W70"


async def test_already_applied_email_is_a_noop(patch_supabase):
    # Rerun after a successful apply: current already equals the new value,
    # so the stale snapshot must not block or rewrite anything.
    calls = patch_supabase([[_existing(email="Real@Dallaglio.co.zw")]])
    body = ProfileContactPatch(
        email="real@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="dummy@example.com")
    result = await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert result["email"] == "Real@Dallaglio.co.zw"
    assert _updates(calls) == []


async def test_formatting_only_id_difference_is_a_noop(patch_supabase):
    calls = patch_supabase([[_existing(id_number="21 - 275641 v21")]])
    body = ProfileContactPatch(
        id_number="21-275641-V21", expected_updated_at=STAMP, expected_id_number="21 - 275641 v21")
    await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert _updates(calls) == []


async def test_one_noop_field_does_not_block_the_other(patch_supabase):
    calls = patch_supabase([
        [_existing(email="real@dallaglio.co.zw", id_number="99-111111-A99")],
        [], [_existing(email="real@dallaglio.co.zw", id_number="05-129066-W70")],
    ])
    body = ProfileContactPatch(
        email="real@dallaglio.co.zw", id_number="05-129066-W70",
        expected_updated_at=STAMP, expected_email="dummy@example.com",
        expected_id_number="99-111111-A99")
    await update_employee_profile_contact(7, body, current_user=MANAGER)
    payload = _updates(calls)[0]["payload"]
    assert set(payload) == {"id_number", "updated_at"}


async def test_stale_version_is_409(patch_supabase):
    calls = patch_supabase([[_existing()]])
    body = ProfileContactPatch(
        email="new@dallaglio.co.zw", expected_updated_at="2026-11-01T08:00:00+00:00", expected_email="")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 409
    assert _updates(calls) == []


async def test_spoiled_snapshot_is_409(patch_supabase):
    calls = patch_supabase([[_existing(email="someone-else@example.com")]])
    body = ProfileContactPatch(
        email="new@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="dummy@example.com")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 409
    assert _updates(calls) == []


async def test_value_owned_by_another_employee_is_409(patch_supabase):
    calls = patch_supabase([[_existing()], [{"id": 9}]])
    body = ProfileContactPatch(email="taken@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 409
    assert _updates(calls) == []


async def test_missing_row_is_404(patch_supabase):
    patch_supabase([[]])
    body = ProfileContactPatch(email="new@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 404


async def test_scoped_out_row_is_404(patch_supabase):
    patch_supabase([[_existing()]])
    scoped = {"role": "manager", "scope": {"kind": "section", "value": "Electrical"}}
    body = ProfileContactPatch(email="new@dallaglio.co.zw", expected_updated_at=STAMP, expected_email="")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=scoped)
    assert exc.value.status_code == 404


async def test_missing_expected_current_value_is_422(patch_supabase):
    patch_supabase([])
    body = ProfileContactPatch(email="new@dallaglio.co.zw", expected_updated_at=STAMP)
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 422


async def test_explicit_clear_is_422(patch_supabase):
    patch_supabase([])
    body = ProfileContactPatch(email=None, expected_updated_at=STAMP, expected_email="x@y.co")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 422


async def test_blank_new_id_number_is_422(patch_supabase):
    patch_supabase([[_existing()]])
    body = ProfileContactPatch(id_number="   ", expected_updated_at=STAMP, expected_id_number="")
    with pytest.raises(HTTPException) as exc:
        await update_employee_profile_contact(7, body, current_user=MANAGER)
    assert exc.value.status_code == 422


def test_invalid_email_rejected_by_model():
    with pytest.raises(ValidationError):
        ProfileContactPatch(email="not-an-email", expected_updated_at=STAMP, expected_email="")


def test_expected_updated_at_is_required():
    with pytest.raises(ValidationError):
        ProfileContactPatch(email="new@dallaglio.co.zw", expected_email="")
