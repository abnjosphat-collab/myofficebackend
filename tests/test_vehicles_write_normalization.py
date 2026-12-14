# tests/test_vehicles_write_normalization.py — _clean_vehicle_write (vehicles.py's
# CrudRouter hooks): trims the identity fields, collapses blank optionals to None so
# the DB never stores empty strings where "not set" is meant.
from app.routers.vehicles import _clean_vehicle_write, _before_create, _before_update


def test_trims_identity_fields():
    result = _clean_vehicle_write({"fleet_number": "  P09 ", "vehicle_type": " Open truck "})
    assert result["fleet_number"] == "P09"
    assert result["vehicle_type"] == "Open truck"


def test_collapses_blank_optionals_to_none():
    result = _clean_vehicle_write({"plate": "", "make_model": "", "department": "", "notes": ""})
    assert result["plate"] is None
    assert result["make_model"] is None
    assert result["department"] is None
    assert result["notes"] is None


def test_preserves_non_blank_optionals():
    result = _clean_vehicle_write({"plate": "ABC 123", "notes": "Scratched door"})
    assert result["plate"] == "ABC 123"
    assert result["notes"] == "Scratched door"


def test_before_create_stamps_timestamps():
    result = _before_create({"fleet_number": "P09", "vehicle_type": "Open truck"})
    assert result["created_at"] == result["updated_at"]
    assert result["created_at"]


def test_before_update_stamps_only_updated_at():
    result = _before_update({"plate": "X"})
    assert "updated_at" in result
    assert "created_at" not in result
