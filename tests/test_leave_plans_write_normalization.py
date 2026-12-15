# tests/test_leave_plans_write_normalization.py — _clean/_before hooks collapse
# blank optionals to None and stamp timestamps (mirrors the drivers pattern).
from app.routers.leave_plans import _before_create, _before_update, _clean


def test_collapses_blank_optionals():
    result = _clean({"department": "", "relieving_officer": "", "note": "", "employee_name": "Ann"})
    assert result["department"] is None
    assert result["relieving_officer"] is None
    assert result["note"] is None
    assert result["employee_name"] == "Ann"


def test_before_create_stamps_both():
    result = _before_create({"employee_name": "Ann"})
    assert result["created_at"] == result["updated_at"]
    assert result["created_at"]


def test_before_update_stamps_only_updated():
    result = _before_update({"note": "x"})
    assert "updated_at" in result
    assert "created_at" not in result
