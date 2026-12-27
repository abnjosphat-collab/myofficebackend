"""NEC contract harness (backend half).

Serves the shared FE/BE contract fixture through the REAL FastAPI routes
(employees, timesheets, leaves, overtime, standby) with an in-memory
Supabase-shaped fake, and dumps the actual JSON responses for the frontend
harness (`app/timesheets/necContract.test.ts` in the frontend repo) to decode.

Usage:  python scripts/contract_export.py <fixture.json> <out.json>
Run from the backend repo root. Auth is overridden to an admin dependency —
route registration, query handling, scope helpers and response serializers
are the real ones; only the database transport and the caller identity are
fixtures. Any non-200 exits 3 so contract drift fails loudly.

The frontend counterpart revision is pinned in the frontend repo at
`scripts/contract/counterpart.json`.
"""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


class FakeQuery:
    def __init__(self, rows):
        self._rows = list(rows)
        self._preds = []
        self._orders = []
        self._slice = None
        self._limit = None

    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self._preds.append(lambda r: r.get(col) == val)
        return self

    def neq(self, col, val):
        self._preds.append(lambda r: r.get(col) != val)
        return self

    def gte(self, col, val):
        self._preds.append(lambda r: r.get(col) is not None and str(r.get(col)) >= str(val))
        return self

    def lte(self, col, val):
        self._preds.append(lambda r: r.get(col) is not None and str(r.get(col)) <= str(val))
        return self

    def gt(self, col, val):
        self._preds.append(lambda r: r.get(col) is not None and str(r.get(col)) > str(val))
        return self

    def lt(self, col, val):
        self._preds.append(lambda r: r.get(col) is not None and str(r.get(col)) < str(val))
        return self

    def in_(self, col, vals):
        vals = list(vals)
        self._preds.append(lambda r: r.get(col) in vals)
        return self

    def is_(self, col, val):
        if val == "null":
            self._preds.append(lambda r: r.get(col) is None)
        else:
            self._preds.append(lambda r: r.get(col) == val)
        return self

    def or_(self, spec):
        parts = []
        depth, cur = 0, ""
        for ch in spec:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        if cur:
            parts.append(cur)
        subs = [self._or_pred(p.strip()) for p in parts if p.strip()]
        self._preds.append(lambda r: any(p(r) for p in subs))
        return self

    @staticmethod
    def _or_pred(part):
        # Forms: col.eq.val · col.not.in.(a,b) · col.is.null · col.in.(a,b) · col.neq.val
        bits = part.split(".", 2)
        if len(bits) == 3:
            col, op, val = bits
            if op == "is" and val == "null":
                return lambda r: r.get(col) is None
            if op == "in" and val.startswith("("):
                vals = [v.strip().strip('"') for v in val[1:-1].split(",")]
                return lambda r: str(r.get(col)) in vals
            if op == "not" and val.startswith("in.("):
                vals = [v.strip().strip('"') for v in val[4:-1].split(",")]
                return lambda r: str(r.get(col)) not in vals
            if op == "eq":
                return lambda r: str(r.get(col)) == val
            if op == "neq":
                return lambda r: str(r.get(col)) != val
        return lambda r: True

    def order(self, col, desc=False, **k):
        self._orders.append((col, desc))
        return self

    def range(self, start, end):
        self._slice = (start, end)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        rows = [r for r in self._rows if all(p(r) for p in self._preds)]
        for col, desc in reversed(self._orders):
            rows.sort(key=lambda r: (r.get(col) is None, str(r.get(col))), reverse=desc)
        if self._slice is not None:
            a, b = self._slice
            rows = rows[a:b + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return SimpleNamespace(data=[dict(r) for r in rows], count=len(rows))


class FakeDB:
    def __init__(self, tables):
        self._tables = tables

    def table(self, name):
        return FakeQuery(self._tables.get(name, []))


def main():
    # `main` (the FastAPI entrypoint) lives at the repo root, not in scripts/.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    fixture_path, out_path = sys.argv[1], sys.argv[2]
    tables = json.loads(Path(fixture_path).read_text(encoding="utf-8"))["tables"]
    fake = FakeDB(tables)

    import main as backend_main
    from app.auth import get_current_user

    patched = []
    for name in ("employees", "timesheets", "leaves", "overtime", "standby"):
        mod = sys.modules.get(f"app.routers.{name}")
        if mod is not None and hasattr(mod, "supabase"):
            mod.supabase = fake
            patched.append(name)
    if len(patched) != 5:
        print(f"contract_export: expected to patch 5 router modules, patched {patched}", file=sys.stderr)
        return 4

    backend_main.app.dependency_overrides[get_current_user] = lambda: {
        "id": "contract-admin", "role": "admin", "email": "contract@example.invalid",
    }

    from fastapi.testclient import TestClient

    client = TestClient(backend_main.app, raise_server_exceptions=False)
    period = "start_date=2026-03-13&end_date=2026-04-12"
    calls = {
        "employees": "/api/employees",
        "timesheets": f"/api/timesheets?{period}&view=nec-register",
        "leaves": f"/api/leaves?{period}",
        "overtime": f"/api/overtime?{period}",
        "standby": "/api/standby",
    }
    out = {}
    for key, path in calls.items():
        r = client.get(path)
        if r.status_code != 200:
            print(f"contract_export: GET {path} -> {r.status_code}: {r.text[:500]}", file=sys.stderr)
            return 3
        body = r.json()
        out[key] = body["data"] if isinstance(body, dict) and "data" in body else body

    try:
        rev = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        rev = "unknown"
    Path(out_path).write_text(json.dumps({"meta": {"backend_revision": rev}, **out}, indent=1), encoding="utf-8")
    print(f"contract_export: wrote {out_path} (backend {rev[:10]}, counts: " + ", ".join(f"{k}={len(v)}" for k, v in out.items()) + ")")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
