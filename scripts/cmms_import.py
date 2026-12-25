"""Load the four eMaint files (Assets/Parts/Contacts/Assignments Clean.xlsx)
into the cmms_* tables. Admin-run, local, idempotent by natural key.

Usage (from backend/):
    venv/Scripts/python.exe scripts/cmms_import.py <folder> [--dry-run]

Matching rules (the report lists everything that did not match):
- assets.equipment_id: Asset ID equals an equipment.equipment_id, else an exact
  description/name match; section follows the matched equipment row.
- assets.parent_asset_id: Parent Asset text equals another asset's description.
- parts.stock_code: Part Number equals a spares.stock_code (stock levels stay
  in spares; the CMMS part is catalogue only).
- contacts: matched to employees by e-mail, then full name, then last+first
  name. Contacts with no personnel record are reported and NOT loaded
  (personnel only, by design).
- assignments: person from the matched contact; asset by the longest asset or
  parent description named inside the Work Order text.

Writes use a raw client, not the audited app client: a 13k-row bulk load must
not write 13k audit rows. This script's printed report is the load's record.
"""
import json
import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

BATCH = 500
PAGE = 1000


def parse_bool(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes", "y")


def parse_int(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return int(float(str(v).strip()))
    except ValueError:
        return None


def text(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def norm_name(v) -> str:
    return " ".join(str(v or "").strip().lower().split())


def asset_row(r: dict) -> dict:
    return {
        "emaint_number": parse_int(r.get("Number")),
        "asset_code": text(r.get("Asset ID")),
        "description": text(r.get("Asset Description")),
        "asset_type": text(r.get("Asset Type")),
        "model_number": text(r.get("Model Number")),
        "manufacturer": text(r.get("Manufacturer")),
        "criticality": text(r.get("Asset Criticality")),
        "department": text(r.get("Department")),
        "parent_asset_text": text(r.get("Parent Asset")),
        "process_area": text(r.get("Process Area")),
        "available_status": text(r.get("Available Status")),
        "available_for_service": parse_bool(r.get("Available For Service"))
        if r.get("Available For Service") is not None else None,
        "planned_production_time": text(r.get("Planned Production Time")),
        "drive_size": text(r.get("Drive Size")),
    }


def part_row(r: dict) -> dict:
    return {
        "emaint_number": parse_int(r.get("Number")),
        "part_number": text(r.get("Part Number")),
        "description": text(r.get("Description")),
        "unit_of_measure": text(r.get("Unit of Measure")),
        "stock_item": parse_bool(r.get("Stock Item?")),
        "critical": parse_bool(r.get("Mark As Critical")),
        "include_in_reorder": parse_bool(r.get("Include in Reorder List?")),
        "disable_part_adjustments": parse_bool(r.get("Disable Part Adjustments?")),
        "stocksite": text(r.get("stocksite")),
    }


def parse_source_datetime(v):
    """eMaint timestamps in the CSV exports are MM-DD-YYYY HH:MM:SS (the second
    component exceeds 12 in the data, which settles the order). Returns an
    ISO string, or the raw text when no known format fits."""
    if v is None or str(v).strip() == "":
        return None
    from datetime import datetime

    raw = str(v).strip()
    for fmt in ("%m-%d-%Y %H:%M:%S", "%m-%d-%Y %H:%M", "%m-%d-%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).isoformat()
        except ValueError:
            continue
    return raw


def scheduled_wo_row(r: dict) -> dict:
    return {
        "emaint_number": parse_int(r.get("Number")),
        "description": text(r.get("Description")),
        "task_text": text(r.get("Task")),
        "type_code": text(r.get("Type")),
        "enabled": parse_bool(r.get("Enabled")),
        "has_projections": parse_bool(r.get("Has Projections")),
        "projection_length": text(r.get("Projection Length")),
        "projection_interval": text(r.get("Projection Interval")),
        "suppression_days": text(r.get("Suppression Days")),
        "populate_children_assets": parse_bool(r.get("Populate children Assets")),
        "copy_custom_fields": parse_bool(r.get("Copy Custom Fields To Work Order")),
        "schedule_interval": text(r.get("Schedule Interval")),
        "schedule_interval_amount": text(r.get("Schedule Interval Amount")),
        "is_shadow": parse_bool(r.get("Is Shadow")),
        "lead_time": text(r.get("Lead Time")),
        "align_based_on": text(r.get("Align next Work Order based on")),
        "start_time": text(r.get("Start Time")),
        "created_by_text": text(r.get("Created By")),
        "updated_by_text": text(r.get("Updated By")),
        "source_created_at": parse_source_datetime(r.get("Created On")),
        "source_updated_at": parse_source_datetime(r.get("Updated On")),
    }


def contact_row(r: dict) -> dict:
    return {
        "contact_code": text(r.get("Contact ID")),
        "emaint_number": parse_int(r.get("Number")),
        "calendar": text(r.get("Calendar")),
        "category": text(r.get("Category")),
        "company": text(r.get("Company")),
        "_name": norm_name(r.get("Full Name / Display Name")),
        "_email": norm_name(r.get("E-mail")).replace(" ", ""),
        "_first": norm_name(r.get("First Name")),
        "_last": norm_name(r.get("Last Name")),
    }


def match_employee(contact: dict, by_email: dict, by_name: dict):
    """Personnel match for one parsed contact row: e-mail, full name, last+first."""
    if contact["_email"] and contact["_email"] in by_email:
        return by_email[contact["_email"]]
    full = contact["_name"] or norm_name(f"{contact['_first']} {contact['_last']}")
    if full and full in by_name:
        return by_name[full]
    swapped = norm_name(f"{contact['_last']} {contact['_first']}")
    return by_name.get(swapped)


def match_asset(work_order_text, assets) -> int | None:
    """Longest asset/parent description named inside the work order text wins.
    `assets` is a list of (id, description, parent_asset_text)."""
    hay = norm_name(work_order_text)
    if not hay:
        return None
    best_id, best_len = None, 0
    for asset_id, description, parent in assets:
        for candidate in (parent, description):
            needle = norm_name(candidate)
            if len(needle) >= 8 and needle in hay and len(needle) > best_len:
                best_id, best_len = asset_id, len(needle)
    return best_id


def read_sheet(path: Path) -> list[dict]:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        return []
    headers = [str(h).strip() if h is not None else "" for h in rows[0]]
    return [dict(zip(headers, r)) for r in rows[1:] if any(v is not None for v in r)]


def _client():
    from dotenv import load_dotenv
    from supabase import create_client

    load_dotenv(BACKEND_DIR / ".env")
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
    if not url or not key:
        raise SystemExit("SUPABASE_URL and SUPABASE_KEY must be set in backend/.env")
    return create_client(url, key)


def _all(db, table: str, columns: str) -> list[dict]:
    out, start = [], 0
    while True:
        rows = db.table(table).select(columns).order("id", desc=False).range(start, start + PAGE - 1).execute().data or []
        out.extend(rows)
        if len(rows) < PAGE:
            return out
        start += PAGE


def _upsert(db, table: str, rows: list[dict], on_conflict: str) -> int:
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        db.table(table).upsert(chunk, on_conflict=on_conflict).execute()
    return len(rows)


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    dry = "--dry-run" in argv
    if len(args) != 1:
        print(__doc__)
        return 2
    folder = Path(args[0])
    db = _client()
    report: dict = {"dry_run": dry}

    employees = _all(db, "employees", "id,employee_id,employee_id_string,first_name,last_name,email")
    by_email = {norm_name(e["email"]): e for e in employees if e.get("email")}
    by_name = {}
    for e in employees:
        by_name.setdefault(norm_name(f"{e.get('first_name') or ''} {e.get('last_name') or ''}"), e)
    equipment = _all(db, "equipment", "id,equipment_id,name,section")
    eq_by_code = {e["equipment_id"]: e for e in equipment if e.get("equipment_id")}
    eq_by_name = {norm_name(e.get("name")): e for e in equipment if e.get("name")}
    spare_codes = {r["stock_code"] for r in _all(db, "spares", "id,stock_code") if r.get("stock_code")}
    report["register_sizes"] = {"employees": len(employees), "equipment": len(equipment),
                                "spares": len(spare_codes)}

    # Assets
    asset_rows, seen_codes, dup_assets = [], set(), []
    for r in read_sheet(folder / "Assets Clean.xlsx"):
        row = asset_row(r)
        if not row["asset_code"] or not row["description"]:
            continue
        if row["asset_code"] in seen_codes:
            dup_assets.append(row["asset_code"])
            continue
        seen_codes.add(row["asset_code"])
        match = eq_by_code.get(row["asset_code"]) or eq_by_name.get(norm_name(row["description"]))
        row["equipment_id"] = match["equipment_id"] if match else None
        row["section"] = match.get("section") if match else None
        asset_rows.append(row)
    report["assets"] = {"rows": len(asset_rows), "duplicate_codes_in_file": dup_assets,
                        "linked_to_equipment": sum(1 for r in asset_rows if r["equipment_id"])}
    if not dry:
        _upsert(db, "cmms_assets", asset_rows, "asset_code")

    # Parent links (needs ids; in dry-run the map comes from the file itself)
    if dry:
        id_by_desc = {norm_name(r["description"]): i + 1 for i, r in enumerate(asset_rows)}
        parent_links = sum(1 for r in asset_rows
                           if r["parent_asset_text"] and norm_name(r["parent_asset_text"]) in id_by_desc)
        report["assets"]["parent_links_resolvable"] = parent_links
        asset_index = [(i + 1, r["description"], r["parent_asset_text"])
                       for i, r in enumerate(asset_rows)]
    else:
        loaded = _all(db, "cmms_assets", "id,asset_code,description,parent_asset_text")
        id_by_desc = {norm_name(a["description"]): a["id"] for a in loaded if a.get("description")}
        links = 0
        for a in loaded:
            pid = id_by_desc.get(norm_name(a.get("parent_asset_text")))
            if pid and pid != a["id"]:
                db.table("cmms_assets").update({"parent_asset_id": pid}).eq("id", a["id"]).execute()
                links += 1
        report["assets"]["parent_links"] = links
        asset_index = [(a["id"], a["description"], a.get("parent_asset_text")) for a in loaded]
        id_by_code = {a["asset_code"]: a["id"] for a in loaded}

    # Parts
    part_rows, seen_parts, dup_parts = [], set(), []
    for r in read_sheet(folder / "Parts Clean.xlsx"):
        row = part_row(r)
        if not row["part_number"] or not row["description"]:
            continue
        if row["part_number"] in seen_parts:
            dup_parts.append(row["part_number"])
            continue
        seen_parts.add(row["part_number"])
        row["stock_code"] = row["part_number"] if row["part_number"] in spare_codes else None
        part_rows.append(row)
    report["parts"] = {"rows": len(part_rows), "duplicate_numbers_in_file": len(dup_parts),
                       "linked_to_spares": sum(1 for r in part_rows if r["stock_code"])}
    if not dry:
        _upsert(db, "cmms_parts", part_rows, "part_number")

    # Contacts: personnel only
    contact_rows, unmatched_contacts = [], []
    contact_by_name: dict[str, dict] = {}
    for r in read_sheet(folder / "Contacts Clean.xlsx"):
        parsed = contact_row(r)
        employee = match_employee(parsed, by_email, by_name)
        if employee is None:
            unmatched_contacts.append(parsed["_name"] or parsed["contact_code"] or "?")
            continue
        row = {k: v for k, v in parsed.items() if not k.startswith("_")}
        row["employee_db_id"] = employee["id"]
        row["employee_id"] = employee.get("employee_id") or employee.get("employee_id_string") or ""
        contact_rows.append(row)
        contact_by_name[parsed["_name"]] = row
    report["contacts"] = {"loaded": len(contact_rows), "not_in_personnel": unmatched_contacts}
    if not dry:
        _upsert(db, "cmms_contacts", contact_rows, "employee_db_id")
        loaded_contacts = _all(db, "cmms_contacts", "id,employee_db_id,employee_id")
        emp_name = {e["id"]: norm_name(f"{e.get('first_name') or ''} {e.get('last_name') or ''}")
                    for e in employees}
        contact_by_name = {emp_name.get(c["employee_db_id"], ""): c for c in loaded_contacts}
    else:
        loaded_contacts = contact_rows

    # Assignments
    assignment_rows, no_asset, no_contact = [], [], []
    for r in read_sheet(folder / "Assignments Clean.xlsx"):
        number = parse_int(r.get("Assignment Number"))
        if number is None:
            continue
        who = norm_name(r.get("Contact"))
        contact = contact_by_name.get(who)
        asset_id = match_asset(r.get("Work Order Id"), asset_index)
        row = {
            "assignment_number": number,
            "contact_id": contact["id"] if contact and "id" in contact else None,
            "employee_db_id": contact["employee_db_id"] if contact else None,
            "employee_id": contact.get("employee_id") if contact else None,
            "asset_id": asset_id,
            "asset_text": text(r.get("Work Order Id")),
            "work_order_text": text(r.get("Work Order Id")),
            "starts_at": text(r.get("From")),
            "ends_at": text(r.get("To")),
            "assignment_status": text(r.get("Assignment Status")),
            "status_code": text(r.get("Status")),
            "created_by_text": text(r.get("Created By")),
            "updated_by_text": text(r.get("Updated By")),
            "source_created_at": text(r.get("Created On")),
            "source_updated_at": text(r.get("Updated On")),
        }
        if contact is None:
            no_contact.append(number)
        if asset_id is None:
            no_asset.append(number)
        assignment_rows.append(row)
    report["assignments"] = {"rows": len(assignment_rows), "without_asset_match": no_asset,
                             "without_personnel_contact": no_contact}
    if not dry:
        _upsert(db, "cmms_assignments", assignment_rows, "assignment_number")

    # Scheduled work orders (their own CSV beside the Clean.xlsx folder)
    swo_path = folder / "Scheduled-WOs.csv"
    if not swo_path.exists():
        swo_path = folder.parent / "Scheduled-WOs.csv"
    if swo_path.exists():
        import csv as _csv

        with open(swo_path, newline="", encoding="utf-8-sig") as fh:
            swo_raw = list(_csv.DictReader(fh))
        name_by_id = {aid: desc for aid, desc, _parent in asset_index}
        swo_rows, seen_numbers = [], set()
        for r in swo_raw:
            row = scheduled_wo_row(r)
            if row["emaint_number"] is None or not row["description"]:
                continue
            if row["emaint_number"] in seen_numbers:
                continue
            seen_numbers.add(row["emaint_number"])
            row["asset_id"] = match_asset(row["description"], asset_index)
            row["asset_text"] = name_by_id.get(row["asset_id"])
            swo_rows.append(row)
        report["scheduled_work_orders"] = {
            "rows": len(swo_rows),
            "asset_matched": sum(1 for r in swo_rows if r["asset_id"] is not None),
            "file": str(swo_path),
        }
        if not dry:
            _upsert(db, "cmms_scheduled_work_orders", swo_rows, "emaint_number")
    else:
        report["scheduled_work_orders"] = {"found": False}

    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
