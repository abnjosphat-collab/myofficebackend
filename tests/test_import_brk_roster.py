# tests/test_import_brk_roster.py — roster importer pure logic: cycle inference
# and override/standby generation from workbook codes.
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from import_brk_roster import build_assignment, infer_cycle, merged_ranges  # noqa: E402


def _codes(pattern, start=date(2027, 1, 1), weeks=12):
    out = {}
    for i in range(weeks * len(pattern)):
        out[start + timedelta(days=i)] = pattern[i % len(pattern)]
    return out


def test_infer_exact_5_2():
    on, off, _phase, cov = infer_cycle(_codes(["D", "D", "D", "D", "D", "O", "O"]))
    assert (on, off) == (5, 2)
    assert cov == 1.0


def test_infer_ignores_leave_days():
    codes = _codes(["D", "D", "D", "D", "D", "O", "O"])
    codes[date(2027, 1, 8)] = "AL"
    codes[date(2027, 1, 9)] = "AL"
    on, off, _phase, cov = infer_cycle(codes)
    assert (on, off) == (5, 2)
    assert cov == 1.0


def test_merged_ranges():
    days = [date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 4)]
    assert merged_ranges(days) == [(date(2027, 1, 1), date(2027, 1, 2)), (date(2027, 1, 4), date(2027, 1, 4))]


def test_build_assignment_overrides_for_leave_and_night():
    emp = {
        "ec_no": "C0001", "name": "Test Person", "department": "Engineering",
        "designation": "Fitter", "relieving": "Relief Person", "weekday_mismatch": 0,
        "codes": _codes(["D", "D", "N", "N", "O", "O"], weeks=4),
    }
    emp["codes"][date(2027, 1, 4)] = "AL"
    emp["codes"][date(2027, 1, 5)] = "AL"
    emp["codes"][date(2027, 1, 6)] = "SB"
    payload, stats = build_assignment(emp, "C0001")
    assert payload["employee_id"] == "C0001"
    assert payload["shift_type"] == "custom"
    assert any(o["type"] == "annual_leave" and o["from"] == "2027-01-04" and o["to"] == "2027-01-05" for o in payload["day_overrides"])
    assert payload["standby_periods"] == [{"from": "2027-01-06", "to": "2027-01-06"}]
    assert any(o.get("label") == "night" for o in payload["day_overrides"])
    assert stats["coverage"] >= 0.9
