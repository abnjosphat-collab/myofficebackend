"""Import the BRK duty roster workbook into Shifts (standby_schedules).

Usage (from backend/):
    .venv/Scripts/python.exe scripts/import_brk_roster.py <workbook.xlsx> --review <out.csv>
    .venv/Scripts/python.exe scripts/import_brk_roster.py <workbook.xlsx> --apply

Review mode (default output) parses the wide Dec-2026..Dec-2027 grids, matches each
employee to the register (EC number, then full name), infers the repeating on/off
cycle, and writes a CSV for checking. Nothing is written to the database.

Apply mode upserts one standby_schedules assignment per matched employee: the
best-fit on/off cycle plus day_overrides carrying every day the workbook differs
from that cycle (night-duty blocks, annual leave, public holidays) and
standby_periods for SB ranges. Unmatched employees are reported and skipped.
Credentials come from backend/.env (SUPABASE_URL / SUPABASE_KEY); never printed.
"""
import argparse
import csv
import re
import sys
from collections import Counter
from datetime import date, timedelta

import openpyxl

MONTHS = {m: i + 1 for i, m in enumerate(
    ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE",
     "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"])}
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
CODE_KIND = {"D": "day", "N": "night", "O": "off", "AL": "annual_leave", "PH": "public_holiday", "SB": "standby"}


def clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def parse_grid(ws):
    """Yield (dates_by_col, employee_rows) from one wide roster sheet."""
    rows = [[clean(c) for c in row] for row in ws.iter_rows(values_only=True)]
    header_at = next((i for i, r in enumerate(rows) if "EC No." in r or "EC No" in r), None)
    if header_at is None:
        return {}, []
    header = rows[header_at]
    month_row = rows[header_at - 1] if header_at > 0 else []
    # Month label per column: merged labels sit on their first column; carry forward.
    month_at_col = {}
    current = None
    for ci, cell in enumerate(month_row):
        m = re.match(r"([A-Z]+)\s+(\d{4})", cell.upper())
        if m and m.group(1) in MONTHS:
            current = (int(m.group(2)), MONTHS[m.group(1)])
        if current and ci >= 6:
            month_at_col[ci] = current
    dates = {}
    weekday_mismatch = 0
    for ci, cell in enumerate(header):
        day_m = re.match(r"^(\d{1,2})\b", cell)
        if not day_m or ci not in month_at_col:
            continue
        year, month = month_at_col[ci]
        try:
            d = date(year, month, int(day_m.group(1)))
        except ValueError:
            continue
        abbr = cell.split()[-1][:3].title() if len(cell.split()) > 1 else ""
        if abbr in WEEKDAYS and WEEKDAYS[d.weekday()] != abbr:
            weekday_mismatch += 1
        dates[ci] = d
    id_cols = {name: i for i, name in enumerate(h.lower() for h in header[:6])}
    employees = []
    for row in rows[header_at + 1:]:
        name = row[id_cols.get("employee name", 1)] if len(row) > 1 else ""
        if not name:
            continue
        def col(keys, default=99):
            for k in keys:
                if k in id_cols and id_cols[k] < len(row):
                    return row[id_cols[k]]
            return ""
        codes = {dates[ci]: row[ci] for ci in dates if ci < len(row) and row[ci]}
        employees.append({
            "ec_no": col(["ec no.", "ec no"]),
            "name": name,
            "department": col(["department"]),
            "designation": col(["designation"]),
            "relieving": col(["relieving officer"]),
            "codes": codes,
            "weekday_mismatch": weekday_mismatch,
        })
    return dates, employees


def infer_cycle(codes: dict):
    """Best (on_days, off_days, phase) over ordinary D/N/O days; phase = position of
    the first date in the cycle (0 = first on day). Returns (on, off, phase, coverage)."""
    if not codes:
        return 0, 0, 0, 0.0
    first = min(codes)
    days = sorted(codes)
    ordinary = [(d, codes[d] != "O") for d in days if codes[d] in ("D", "N", "O")]
    best = (0, 1, 0, -1.0)
    for length in range(2, 32):
        for on in range(1, length):
            for phase in range(length):
                ok = 0
                for d, is_on in ordinary:
                    pos = ((d - first).days + phase) % length
                    if (pos < on) == is_on:
                        ok += 1
                score = ok / len(ordinary)
                if score > best[3]:
                    best = (on, length - on, phase, score)
    return best


def merged_ranges(day_list):
    ranges = []
    for d in sorted(day_list):
        if ranges and (d - ranges[-1][1]).days == 1:
            ranges[-1] = (ranges[-1][0], d)
        else:
            ranges.append((d, d))
    return ranges


def build_assignment(emp, matched_id):
    codes = emp["codes"]
    first = min(codes) if codes else date(2026, 12, 1)
    on_days, off_days, phase, coverage = infer_cycle(codes)
    length = on_days + off_days
    # cycle_start_date: the first date (>= first) whose cycle position is 0.
    start = first - timedelta(days=phase) if phase else first
    kinds = Counter(codes.values())
    day_only = kinds.get("N", 0) == 0
    night_only = kinds.get("D", 0) == 0 and kinds.get("N", 0) > 0
    shift_label = "day" if day_only else "night" if night_only else None

    def predicted_on(d):
        return ((d - start).days % length) < on_days if length else True

    overrides = []
    for d in sorted(codes):
        code = codes[d]
        if code == "AL":
            overrides.append((d, {"type": "annual_leave", "status": "off"}))
        elif code == "PH":
            overrides.append((d, {"type": "public_holiday", "status": "off"}))
        elif code == "N" and not night_only:
            overrides.append((d, {"type": "custom", "status": "on", "label": "night"}))
        elif code in ("D", "N") and not predicted_on(d):
            overrides.append((d, {"type": "work_off_day", "status": "on", "label": "night" if code == "N" else "day"}))
        elif code == "O" and predicted_on(d):
            overrides.append((d, {"type": "custom", "status": "off"}))
    # Merge consecutive days sharing the same event shape.
    merged = []
    for d, ev in overrides:
        sig = (ev["type"], ev.get("status"), ev.get("label"))
        if merged and merged[-1][0] == sig and (d - merged[-1][2]).days == 1:
            merged[-1][2] = d
        else:
            merged.append([sig, d, d, ev])
    day_overrides = [
        {"from": a.isoformat(), "to": b.isoformat(), **ev}
        for (_sig, a, b, ev) in [(m[0], m[1], m[2], m[3]) for m in merged]
    ]
    standby = [
        {"from": a.isoformat(), "to": b.isoformat()}
        for a, b in merged_ranges([d for d, c in codes.items() if c == "SB"])
    ]
    unknown = sorted({c for c in codes.values() if c not in CODE_KIND})
    payload = {
        "employee_id": matched_id,
        "employee_name": emp["name"],
        "designation": emp["designation"] or None,
        "department": emp["department"] or None,
        "shift_type": "custom",
        "on_days": on_days,
        "off_days": off_days,
        "cycle_start_date": start.isoformat(),
        "shift_label": shift_label,
        "notes": (f"Imported from BRK roster workbook. Relieving officer: {emp['relieving']}."
                  if emp["relieving"] else "Imported from BRK roster workbook."),
        "day_overrides": day_overrides,
        "standby_periods": standby,
        "is_active": True,
    }
    stats = {
        "coverage": coverage, "on_days": on_days, "off_days": off_days,
        "cycle_start": start.isoformat(), "overrides": len(day_overrides),
        "standby_ranges": len(standby), "unknown_codes": ",".join(unknown),
        "weekday_mismatch": emp["weekday_mismatch"],
        "counts": dict(kinds),
    }
    return payload, stats


def load_register():
    import os
    from pathlib import Path
    from dotenv import load_dotenv
    # backend/.env normally sits beside scripts/; in a linked worktree it may not,
    # so also try the cwd and the canonical sibling checkout.
    candidates = [
        Path(__file__).resolve().parent.parent / ".env",
        Path.cwd() / ".env",
        Path.cwd().parent / "backend" / ".env",
    ]
    for cand in candidates:
        if cand.exists():
            load_dotenv(cand)
            break
    from supabase import create_client
    client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    rows = []
    start = 0
    while True:
        page = client.table("employees").select("employee_id, first_name, last_name").range(start, start + 999).execute().data or []
        rows += page
        if len(page) < 1000:
            break
        start += 1000
    by_id = {}
    by_name = {}
    for r in rows:
        if r.get("employee_id"):
            by_id[r["employee_id"].strip().upper()] = r["employee_id"]
        full = f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip().lower()
        if full:
            by_name.setdefault(full, r["employee_id"])
    return client, by_id, by_name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workbook")
    ap.add_argument("--review", help="write the review CSV here (review mode)")
    ap.add_argument("--apply", action="store_true", help="write assignments to standby_schedules")
    args = ap.parse_args()

    wb = openpyxl.load_workbook(args.workbook, data_only=True)
    sheets = [s for s in ("NEC Engineering", "ENGINEERING ARTISANS") if s in wb.sheetnames]
    if not sheets:
        sheets = wb.sheetnames[:2]
    client, by_id, by_name = load_register()
    results = []
    seen_ids = set()
    for sheet in sheets:
        _dates, employees = parse_grid(wb[sheet])
        for emp in employees:
            matched, method = None, ""
            ec = emp["ec_no"].strip().upper()
            if ec and ec in by_id:
                matched, method = by_id[ec], "ec_no"
            elif emp["name"].strip().lower() in by_name:
                matched, method = by_name[emp["name"].strip().lower()], "name"
            if matched and matched.upper() in seen_ids:
                results.append({**emp, "matched": matched, "method": "duplicate-skipped", "payload": None, "stats": {}})
                continue
            if matched:
                seen_ids.add(matched.upper())
            payload, stats = build_assignment(emp, matched) if matched else (None, {})
            results.append({**emp, "matched": matched, "method": method, "payload": payload, "stats": stats})

    if args.review:
        with open(args.review, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["sheet", "ec_no", "name", "matched_employee_id", "match", "department", "designation",
                        "relieving", "on_days", "off_days", "cycle_start", "coverage_pct", "overrides",
                        "standby_ranges", "unknown_codes", "weekday_mismatch", "code_counts"])
            for r in results:
                s = r["stats"]
                w.writerow([r.get("sheet", ""), r["ec_no"], r["name"], r["matched"] or "", r["method"],
                            r["department"], r["designation"], r["relieving"],
                            s.get("on_days", ""), s.get("off_days", ""), s.get("cycle_start", ""),
                            f"{s.get('coverage', 0) * 100:.1f}" if s else "", s.get("overrides", ""),
                            s.get("standby_ranges", ""), s.get("unknown_codes", ""),
                            r["weekday_mismatch"], s.get("counts", {})])
        print(f"review written: {args.review} ({len(results)} rows)")

    matched_rows = [r for r in results if r["payload"]]
    print(f"employees parsed={len(results)} matched={len(matched_rows)} unmatched={len(results) - len(matched_rows)}")
    for r in results:
        if not r["matched"]:
            print(f"  UNMATCHED: {r['ec_no']} {r['name']}")

    if args.apply:
        applied = updated = 0
        for r in matched_rows:
            payload = r["payload"]
            from typing import cast
            existing = cast(list[dict], client.table("standby_schedules").select("id").eq("employee_id", payload["employee_id"]).execute().data or [])
            if existing:
                client.table("standby_schedules").update(payload).eq("id", existing[0]["id"]).execute()
                updated += 1
            else:
                client.table("standby_schedules").insert(payload).execute()
                applied += 1
        print(f"applied: inserted={applied} updated={updated}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
