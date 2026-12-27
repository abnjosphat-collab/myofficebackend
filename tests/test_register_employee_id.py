# tests/test_register_employee_id.py — the stable-link stamp lookup (item 3):
# exactly one register row for the number stamps its id; absent or ambiguous
# (two rows, same number) stamps nothing, leaving the mine-number fallback.
from app.scope import register_employee_id


class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *args, **kwargs):
        return self

    def eq(self, col, val):
        self._rows = [r for r in self._rows if str(r.get(col)) == str(val)]
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def execute(self):
        return _Resp(list(self._rows))


class _Db:
    def __init__(self, employees):
        self._employees = employees

    def table(self, name):
        assert name == "employees"
        return _Query(list(self._employees))


def test_single_register_row_stamps_its_id():
    db = _Db([{"id": 101, "employee_id": "C1160"}])
    assert register_employee_id(db, "C1160") == 101
    assert register_employee_id(db, " C1160 ") == 101  # trimmed like the register check


def test_unknown_number_stamps_nothing():
    db = _Db([{"id": 101, "employee_id": "C1160"}])
    assert register_employee_id(db, "C9999") is None
    assert register_employee_id(db, "") is None
    assert register_employee_id(db, None) is None


def test_ambiguous_number_stamps_nothing():
    db = _Db([{"id": 101, "employee_id": "C1160"}, {"id": 202, "employee_id": "C1160"}])
    assert register_employee_id(db, "C1160") is None
