# tests/test_checklists.py — sheet-name trade/frequency parsing (the parser's
# naming rules), outcome validation, and record shaping defect counts.
import pytest
from fastapi import HTTPException

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from parse_checklists import parse_sheet_name  # noqa: E402
from app.routers.checklists import ResultIn, _shape_record, _valid_results  # noqa: E402


@pytest.mark.parametrize("sheet,expected", [
    ("Electrician Daily", ("Electrician", "Daily")),
    ("Daily Boilermaker", ("Boilermaker", "Daily")),
    ("Operator Daily", ("Operator", "Daily")),
    ("Weekly Fitter", ("Fitter", "Weekly")),
    ("Daily driver", ("Operator", "Daily")),
    ("10000km Service Mechanic", ("Mechanic", "10000km Service")),
    ("20000km Service Mechanic", ("Mechanic", "20000km Service")),
    ("MONTHLY ELECTRICIAN", ("Electrician", "Monthly")),
])
def test_parse_sheet_name(sheet, expected):
    assert parse_sheet_name(sheet) == expected


def test_valid_results_accepts_known_outcomes_without_db_when_empty():
    assert _valid_results(1, []) == []


def test_valid_results_rejects_unknown_outcome():
    with pytest.raises(HTTPException) as exc:
        _valid_results(1, [ResultIn(item_id=1, outcome="broken")])
    assert exc.value.status_code == 422


def test_shape_record_counts_defects():
    record = {"id": 7, "status": "submitted"}
    results = [
        {"item_id": 1, "outcome": "ok"},
        {"item_id": 2, "outcome": "defect", "note": "Cracked guard"},
        {"item_id": 3, "outcome": "na"},
        {"item_id": 4, "outcome": "defect"},
    ]
    shaped = _shape_record(record, results)
    assert shaped["defect_count"] == 2
    assert shaped["answered_count"] == 4
    assert shaped["results"] == results
