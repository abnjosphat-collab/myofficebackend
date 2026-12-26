"""Three-level signing eligibility (app/signature_levels.py): who may sign
which level from their personnel designation, strict order, and how the
signer's designation is resolved from their account."""
import pytest

from app.signature_levels import can_sign, next_level, resolve_designation


@pytest.mark.parametrize("designation", ["Winder Technician Electrical", "Winder Technician Mechanical", "Foreman", "Supervisor"])
def test_level_1_foreman_line(designation):
    assert can_sign(1, designation)


@pytest.mark.parametrize("designation", ["Engineering Manager", "Graduate Trainee", "Fitter", "Planning Superintendent", None, ""])
def test_level_1_refuses_everyone_else(designation):
    assert not can_sign(1, designation)


@pytest.mark.parametrize("designation", ["Planning Superintendent", "Mine Manager", "Graduate Trainee", "Foreman", "Supervisor"])
def test_level_2_management_trainee_and_foreman_stand_in(designation):
    assert can_sign(2, designation)


def test_level_2_never_the_engineering_manager():
    assert not can_sign(2, "Engineering Manager")
    assert not can_sign(2, "Fitter")


@pytest.mark.parametrize("designation", ["Engineering Manager", "Planning Superintendent", "Mine Manager"])
def test_level_3_hod_line(designation):
    assert can_sign(3, designation)


@pytest.mark.parametrize("designation", ["Graduate Trainee", "Foreman", "Winder Technician", "Fitter", None])
def test_level_3_refuses_everyone_else(designation):
    assert not can_sign(3, designation)


def test_next_level_walks_in_order():
    assert next_level({}) == 1
    assert next_level({"sig_level_1_by": "A"}) == 2
    assert next_level({"sig_level_1_by": "A", "sig_level_2_by": "B"}) == 3
    assert next_level({"sig_level_1_by": "A", "sig_level_2_by": "B", "sig_level_3_by": "C"}) is None
    assert next_level(None) == 1


class _Resp:
    def __init__(self, data):
        self.data = data


class _Q:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *a, **k):
        return self

    def ilike(self, *a, **k):
        return self

    def limit(self, n):
        return self

    def execute(self):
        return _Resp(self._rows)


class _DB:
    def __init__(self, rows):
        self._rows = rows

    def table(self, name):
        assert name == "employees"
        return _Q(self._rows)


def test_resolve_by_email():
    db = _DB([{"email": "w@mine.co.zw", "designation": "Winder Technician"}])
    assert resolve_designation(db, {"email": "W@mine.co.zw", "name": "Someone Else"}) == "Winder Technician"


def test_resolve_by_unique_full_name_fallback():
    db = _DB([{"first_name": "Jane", "last_name": "Doe", "designation": "Foreman"}])
    assert resolve_designation(db, {"email": "j@x.com", "name": "jane  doe"}) == "Foreman"


def test_resolve_ambiguous_name_fails_closed():
    db = _DB([
        {"first_name": "Jane", "last_name": "Doe", "designation": "Foreman"},
        {"first_name": "Jane", "last_name": "Doe", "designation": "Fitter"},
    ])
    assert resolve_designation(db, {"email": "j@x.com", "name": "Jane Doe"}) is None


def test_resolve_no_match_fails_closed():
    db = _DB([{"first_name": "Jane", "last_name": "Doe", "designation": "Foreman"}])
    assert resolve_designation(db, {"email": "j@x.com", "name": "John Smith"}) is None
    assert resolve_designation(db, {}) is None


# ─── GET /api/signatures/my-levels (the caller's own signable levels) ───────

@pytest.mark.asyncio
@pytest.mark.parametrize("designation,levels", [
    ("Winder Technician", [1]),
    ("Foreman", [1, 2]),
    ("Graduate Trainee", [2]),
    ("Planning Superintendent", [2, 3]),
    ("Engineering Manager", [3]),
    ("Clerk", []),
    (None, []),
])
async def test_my_signature_levels(monkeypatch, designation, levels):
    import app.routers.signatures as sig

    monkeypatch.setattr(sig, "resolve_designation", lambda *a, **k: designation)
    result = await sig.my_signature_levels(user={"user_id": "u1", "email": "u@x.com"})
    assert result == {"designation": designation, "levels": levels}
