"""Parse the paper checklist workbooks into a SQL seed for the checklist templates.

Usage (from backend/):
    .venv/Scripts/python.exe scripts/parse_checklists.py <checklists.zip> <out.sql>

Reads the owner's checklist zip (one workbook per machine type; each sheet is a
trade x frequency checklist with SECTION headings and a
No | Component | Inspection Task | Method | Standard table). Catalogue workbooks
(eMAINT, PM Strategy, PM Register) are cross-checks, not forms, and are skipped;
Checklists Books QTY supplies document numbers by asset/type/craft. The two
Conveyor .docx files are parsed as plain weekly lists.

Output SQL truncates and reseeds checklist_templates/sections/items, so re-running
is safe before go-live. Item counts and skipped sheets are printed for review.
"""
import io
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

import openpyxl

FILE_MACHINE = {
    "Winder Checklists.xlsx": "Winder",
    "HOWO TIPPER TRUCKS CHECKLISTS.xlsx": "HOWO Tipper Trucks",
    "Pool Vehicles Inspection Checklists.xlsx": "Pool Vehicles",
    "Compressors Checklists.xlsx": "Compressors",
    "Locomotive Checklists.xlsx": "Locomotives",
    "10.5L Loading station checklist.xlsx": "10.5L Loading Station",
    "5L Loading station checklists.xlsx": "5L Loading Station",
    "6L Loading station checklists.xlsx": "6L Loading Station",
    "21B Air Loader checklist.xlsx": "21B Air Loader",
    "Coco Pan Checklists.xlsx": "Coco Pan",
    "Conveyor Checklists .xlsx": "Conveyor",
    "Feed Boxes Checklists.xlsx": "Feed Boxes",
    "Granby Cars Checklists.xlsx": "Granby Cars",
    "LF230 Scrapper Winch Checklists.xlsx": "LF230 Scrapper Winch",
    "RNE Pumps Checklists.xlsx": "RNE Pumps",
    "Scanlan Winch Checklists.xlsx": "Scanlan Winch",
    "Substation Checklist.xlsx": "Substation",
    "Surface Orebin Checklists.xlsx": "Surface Orebin",
    "Surface Overland Conveyor Checklists.xlsx": "Surface Overland Conveyor",
    "Ventilation Fans Checklists.xlsx": "Ventilation Fans",
}
SKIP_FILES = {
    "eMAINT Checklists.xlsx", "PM Strategy Schedule.xlsx",
    "PlannedMaintenanceChecklistRegister.xlsx", "PUG Checklist Summary Schedule.xlsx",
}
ASSET_ALIASES = {"Winder": ["Winder", "Winders"], "Compressors": ["Compressor", "Compressors"]}

FREQ_WORDS = ["daily", "weekly", "monthly", "quarterly", "quartely", "annual", "pre-use", "pre use", "start of shift"]
TRADES = ["operator", "electrician", "fitter", "boilermaker", "rigger", "mechanic", "auto", "driver", "artisan"]


def clean(v) -> str:
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()


def parse_sheet_name(name: str):
    """'Electrician Daily' -> (Electrician, Daily); '10000km Service Mechanic' -> (Mechanic, 10000km Service)."""
    low = name.lower().strip()
    km = re.search(r"(\d[\d,]*)\s*km\s*service", low)
    if km:
        rest = [w for w in re.findall(r"[a-z]+", low) if w not in ("km", "service")]
        trade = next((t.title() for t in TRADES if t in rest), "Mechanic")
        return trade, f"{km.group(1).replace(',', '')}km Service"
    freq = next((f for f in FREQ_WORDS if f in low), None)
    trade = next((t.title() for t in TRADES if re.search(rf"\b{t}\b", low)), None)
    if freq == "start of shift":
        freq_label = "Daily"
    elif freq:
        freq_label = freq.title()
    else:
        freq_label = "Daily"
    if trade == "Driver":
        trade = "Operator"
    return trade or "Operator", freq_label


def sheet_rows(ws):
    return [[clean(c) for c in row] for row in ws.iter_rows(values_only=True)]


def meta_value(rows, label):
    for row in rows:
        for i, cell in enumerate(row):
            if cell.lower().startswith(label):
                for nxt in row[i + 1:]:
                    if nxt:
                        return nxt
    return ""


def parse_checklist_sheet(ws):
    rows = sheet_rows(ws)
    header_at = None
    cols = {}
    for idx, row in enumerate(rows):
        low = [c.lower() for c in row]
        task_col = next((i for i, c in enumerate(low) if c.startswith("inspection task")), None)
        if "component" in low and task_col is not None:
            header_at = idx
            cols = {"component": low.index("component"), "inspection task": task_col}
            for name in ("method", "standard"):
                if name in low:
                    cols[name] = low.index(name)
            break
    if header_at is None:
        return None
    title = ""
    for row in rows[:header_at]:
        for cell in row:
            if ("CHECKLIST" in cell.upper() or "INSPECTION" in cell.upper()) and len(cell) > len(title):
                title = cell
    sections = []
    current = None
    for row in rows[header_at + 1:]:
        joined = " ".join(c for c in row if c)
        if joined.upper().startswith("SECTION"):
            current = {"title": joined.strip(" �-"), "items": []}
            sections.append(current)
            continue
        comp = row[cols["component"]] if cols.get("component", 99) < len(row) else ""
        task = row[cols["inspection task"]] if cols.get("inspection task", 99) < len(row) else ""
        if comp.lower() == "component" and task.lower().startswith("inspection task"):
            continue  # repeated column header after a SECTION heading
        if comp and task:
            if current is None:
                current = {"title": "Checks", "items": []}
                sections.append(current)
            current["items"].append({
                "component": comp,
                "task": task,
                "method": row[cols["method"]] if cols.get("method", 99) < len(row) else "",
                "standard": row[cols["standard"]] if cols.get("standard", 99) < len(row) else "",
            })
    sections = [s for s in sections if s["items"]]
    if not sections:
        return None
    return {
        "title": title or ws.title,
        "document_no": meta_value(rows, "document no"),
        "frequency_text": meta_value(rows, "frequency"),
        "sections": sections,
    }


def docno_index(zf):
    """Books QTY: (asset, type, craft) -> document number (BMS-...)."""
    index = {}
    if "Checklists Books QTY.xlsx" not in zf.namelist():
        return index
    wb = openpyxl.load_workbook(io.BytesIO(zf.read("Checklists Books QTY.xlsx")), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    for row in ws.iter_rows(values_only=True):
        cells = [clean(c) for c in row]
        if len(cells) >= 4 and cells[0].startswith("BMS-"):
            index[(cells[1].lower(), cells[2].lower(), cells[3].lower())] = cells[0]
    return index


def type_key(freq_label):
    return {"daily": "daily inspection", "weekly": "weekly pm", "monthly": "monthly pm",
            "pre-use": "pre-use"}.get(freq_label.lower(), freq_label.lower())


def parse_docx(data: bytes):
    """Weekly conveyor lists: table rows (component | task | ...) or plain lines."""
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    items = []
    for tbl in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tbl"):
        for tr in tbl.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tr"):
            cells = []
            for tc in tr.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tc"):
                cells.append(clean(" ".join(t.text or "" for t in tc.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"))))
            cells = [c for c in cells if c]
            if len(cells) >= 2 and cells[0].lower() not in ("no", "component"):
                items.append({"component": cells[0][:120], "task": cells[1][:300],
                              "method": cells[2][:60] if len(cells) > 2 else "",
                              "standard": cells[3][:120] if len(cells) > 3 else ""})
    return items


def esc(s) -> str:
    return "'" + str(s or "").replace("'", "''") + "'"


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    zf = zipfile.ZipFile(sys.argv[1])
    index = docno_index(zf)
    templates = []
    seen = set()
    report = []

    for fname in sorted(zf.namelist()):
        base = fname.split("/")[-1]
        if base in SKIP_FILES or base == "Checklists Books QTY.xlsx":
            report.append(f"SKIP catalogue/index: {fname}")
            continue
        if base.lower().endswith(".docx"):
            if "Conveyor Belt" not in base:
                report.append(f"SKIP docx (handled by xlsx twin): {fname}")
                continue
            items = parse_docx(zf.read(fname))
            existing = next((t for t in templates if t["machine_type"] == "Conveyor Belt"), None)
            if items and (existing is None or len(items) > len(existing["sections"][0]["items"])):
                if existing is not None:
                    templates.remove(existing)
                templates.append({
                    "machine_type": "Conveyor Belt", "title": "Conveyor Belt Weekly Maintenance Checklist",
                    "trade": "Fitter", "frequency": "Weekly", "document_no": "",
                    "sections": [{"title": "Checks", "items": items}],
                })
                report.append(f"DOCX {fname}: {len(items)} items (kept)")
            else:
                report.append(f"DOCX {fname}: {len(items)} items (duplicate or empty, skipped)")
            continue
        if base not in FILE_MACHINE:
            report.append(f"SKIP unmapped: {fname}")
            continue
        machine = FILE_MACHINE[base]
        wb = openpyxl.load_workbook(io.BytesIO(zf.read(fname)), read_only=True, data_only=True)
        used = skipped = 0
        for ws in wb.worksheets:
            parsed = parse_checklist_sheet(ws)
            if not parsed:
                skipped += 1
                continue
            trade, freq = parse_sheet_name(ws.title)
            key = (machine, trade, freq, tuple(i["task"] for i in parsed["sections"][0]["items"][:3]))
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            doc_no = parsed["document_no"]
            if not doc_no:
                for alias in ASSET_ALIASES.get(machine, [machine]):
                    doc_no = index.get((alias.lower(), type_key(freq), trade.lower()), "") or doc_no
            templates.append({
                "machine_type": machine, "title": parsed["title"], "trade": trade,
                "frequency": freq, "document_no": doc_no, "sections": parsed["sections"],
            })
            used += 1
        report.append(f"{machine}: {used} checklists, {skipped} sheets skipped ({fname})")

    out = []
    out.append("-- Checklist template seed. GENERATED by scripts/parse_checklists.py from the owner's")
    out.append("-- paper checklist workbooks. Re-running truncates and reseeds these three tables;")
    out.append("-- run only before go-live (or when templates are intentionally refreshed).")
    out.append("TRUNCATE checklist_results, checklist_records, checklist_items, checklist_sections, checklist_templates RESTART IDENTITY CASCADE;")
    tid = sid = iid = 0
    t_rows, s_rows, i_rows = [], [], []
    for t in templates:
        tid += 1
        t_rows.append(f"({tid}, {esc(t['machine_type'])}, {esc(t['title'])}, {esc(t['trade'])}, {esc(t['frequency'])}, {esc(t['document_no'])})")
        for sec in t["sections"]:
            sid += 1
            s_rows.append(f"({sid}, {tid}, {esc(sec['title'])})")
            for it in sec["items"]:
                iid += 1
                i_rows.append(f"({iid}, {sid}, {esc(it['component'])}, {esc(it['task'])}, {esc(it['method'])}, {esc(it['standard'])})")
    def batches(rows, cols, table):
        for i in range(0, len(rows), 400):
            yield f"INSERT INTO {table} ({cols}) VALUES " + ",\n".join(rows[i:i + 400]) + ";"
    out += batches(t_rows, "id, machine_type, title, trade, frequency, document_no", "checklist_templates")
    out += batches(s_rows, "id, template_id, title", "checklist_sections")
    out += batches(i_rows, "id, section_id, component, task, method, standard", "checklist_items")
    out.append("SELECT setval('checklist_templates_id_seq', (SELECT MAX(id) FROM checklist_templates));")
    out.append("SELECT setval('checklist_sections_id_seq', (SELECT MAX(id) FROM checklist_sections));")
    out.append("SELECT setval('checklist_items_id_seq', (SELECT MAX(id) FROM checklist_items));")
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")

    print("\n".join(report))
    print(f"TEMPLATES={len(templates)} ITEMS={iid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
